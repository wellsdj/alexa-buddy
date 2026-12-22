"""Claude, recorded. The first time a question is asked the real Claude answers and every piece of the reply is kept with
when it arrived. After that the recording plays back at the same speed, for nothing.

A recording belongs to the exact prompt, tools and words that made it. Change the prompt and it no longer counts: with a
budget (--live 0.20) it is asked again, without one the old reply is used and reported as stale, never passed off as new."""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import re
import time
from pathlib import Path

import httpx2 as httpx  # (what the Claude library speaks)

case: contextvars.ContextVar[dict] = contextvars.ContextVar("bench_case", default={})
_WORDS = re.compile(r"\b(?:mon|tues|wednes|thurs|fri|satur|sun)day\b|\b(?:january|february|march|april|may|june|july|august|"
                    r"september|october|november|december)\b|\d+")


def _norm(x) -> str:
    return _WORDS.sub("#", json.dumps(x, sort_keys=True).lower())


def _last_words(body: dict) -> str:
    out = ""
    for m in body.get("messages", []):
        c = m.get("content")
        parts = [c] if isinstance(c, str) else [b.get("text") or json.dumps(b.get("content", b.get("input", ""))) for b in c or []
                                                if not str(b.get("text", "")).startswith("<context>")]
        out += "|" + " ".join(str(p) for p in parts)
    return re.sub(r"[^a-z0-9|]+", " ", out.lower())


def keys(body: dict) -> tuple[str, str]:
    """(exact: the prompt and all, loose: only what was said)."""
    h = lambda s: hashlib.sha1(s.encode()).hexdigest()[:20]  # noqa: E731
    who = f"{body.get('model')}|{bool(body.get('tools'))}|{body.get('stream', False)}|{case.get().get('id')}|"
    said = _last_words(body)
    small = {k: v for k, v in body.items() if k not in ("messages", "metadata")}
    return h(who + _norm(small) + _norm(body.get("messages")) + said), h(who + re.sub(r"\d+", "#", said))


UNANSWERED_S = 2.5


class OverBudget(Exception):
    pass


class Cassette(httpx.AsyncBaseTransport):
    def __init__(self, path: Path, budget_usd: float, price):
        self.path, self.budget, self.price = path, budget_usd, price
        self.spent, self.live, self.replayed, self.stale, self.missing = 0.0, 0, 0, 0, 0
        self.tapes = json.loads(path.read_text()) if path.exists() else {}
        self.real = httpx.AsyncHTTPTransport(http2=False, retries=1, limits=httpx.Limits(max_connections=20, max_keepalive_connections=20, keepalive_expiry=120))  # (as Buddy keeps them)
        self.draining: set[asyncio.Task] = set()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raw = await request.aread()
        if request.method != "POST" or not raw:
            if self.spent < self.budget:  # recording: open the connections for real, as Buddy does, so replies aren't timed cold
                res = await self.real.handle_async_request(request)
                await res.aread()
                await res.aclose()
            return httpx.Response(200, json={})  # (the connection warm-up)
        body = json.loads(raw)
        exact, loose = keys(body)
        tape = self.tapes.get(exact)
        if tape is None and self.spent < self.budget:
            return await self._record(request, body, exact, loose)
        if tape is None:
            tape = next((t for t in reversed(list(self.tapes.values())) if t["loose"] == loose), None)
            self.stale += tape is not None
        if tape is None:
            # Buddy asks two judges at once and hangs up on the slow one when the quick one says yes, so that one was never
            # recorded. It only counts as missing if Buddy is still waiting for it later than any real reply takes.
            await asyncio.sleep(UNANSWERED_S)
            self.missing += 1
            case.get().setdefault("missing", []).append(_last_words(body)[-80:])
            return httpx.Response(529, json={"type": "error", "error": {"type": "overloaded_error", "message": "not recorded"}})
        self.replayed += 1
        return httpx.Response(200, headers={"content-type": tape["type"]}, stream=_Replay(tape))

    async def _record(self, request, body, exact, loose) -> httpx.Response:
        self.live += 1
        self.spent += 0.002  # held against the budget until the real figure is in
        request.headers["accept-encoding"] = "identity"
        t0 = time.monotonic()
        res = await self.real.handle_async_request(request)
        head = time.monotonic() - t0
        if res.status_code != 200:
            return res
        tape = {"loose": loose, "type": res.headers.get("content-type", ""), "head": round(head, 3), "chunks": [],
                "said": _last_words(body)[-90:], "model": body.get("model")}
        q: asyncio.Queue = asyncio.Queue()

        async def pull():  # to the end, even if Buddy stops listening: half a recording is no use
            try:
                async for piece in res.stream:
                    tape["chunks"].append([round(time.monotonic() - t0 - head, 3), piece.decode("utf-8", "surrogateescape")])
                    q.put_nowait(piece)
                self.tapes[exact] = tape
                self.save()  # (a run that's stopped halfway keeps what it paid for)
                self.spent += self._cost(tape) - 0.002
            finally:
                q.put_nowait(None)
                await res.aclose()
        t = asyncio.create_task(pull())
        self.draining.add(t)
        t.add_done_callback(self.draining.discard)
        return httpx.Response(200, headers={"content-type": tape["type"]}, stream=_Live(q))

    def _cost(self, tape: dict) -> float:
        text = "".join(c[1] for c in tape["chunks"])
        use: dict[str, int] = {}
        for k, v in re.findall(r'"(input_tokens|output_tokens|cache_creation_input_tokens|cache_read_input_tokens|web_search_requests)":\s*(\d+)', text):
            use[k] = max(use.get(k, 0), int(v))
        return self.price(tape["model"], use)

    async def finish(self) -> None:
        if self.draining:
            await asyncio.wait(self.draining, timeout=40)
        self.save()
        await self.real.aclose()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.tapes))
        tmp.replace(self.path)


class _Live(httpx.AsyncByteStream):
    def __init__(self, q):
        self.q = q

    async def __aiter__(self):
        while (piece := await self.q.get()) is not None:
            yield piece


class _Replay(httpx.AsyncByteStream):
    def __init__(self, tape):
        self.tape, self.t0 = tape, time.monotonic()

    async def __aiter__(self):
        for at, piece in self.tape["chunks"]:
            wait = self.t0 + self.tape["head"] + at - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            yield piece.encode("utf-8", "surrogateescape")
