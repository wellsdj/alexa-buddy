"""Claude (Anthropic) as Buddy's brain: chat with tools, web search, and a key check.

brain.py and memory.py build OpenAI-style messages (the common format). They're converted to the
Messages API here and replies are converted back, so nothing else needs to know which brain
answered. Claude's own reply blocks (thinking and tool calls) travel with the assistant message
under "_claude", so they go back unchanged in the next round of a tool loop, as the API requires.

Haiku thinks before answering (adaptive thinking); "effort" sets how hard: low for everyday
replies so they come back fast, high for big jobs. Sampling settings like temperature are not
sent: current models only accept their defaults.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime
from dataclasses import dataclass, field

try:
    import anthropic
except ImportError:  # an old install that hasn't been updated yet
    anthropic = None

from . import spend, timing
from .config import Settings
from .llm import ChatResult, LLMError

log = logging.getLogger("buddy.claude")

EFFORT = {"fast": "low", "smart": "medium", "judge": "low"}  # smart: a spoken answer, not an essay
JSON_ONLY = "Reply with a single JSON object and nothing else."
NOT_INSTALLED = "the Claude library isn't installed yet: double-click Update Buddy"
SEARCH_SYSTEM = ("Search the web and answer in 2-4 plain sentences suitable for reading aloud. "
                 "Include dates and numbers that matter. No links.")


@dataclass
class ClaudeResult(ChatResult):
    blocks: list[dict] = field(default_factory=list)

    @property
    def assistant_message(self) -> dict:
        msg = super().assistant_message
        msg["_claude"] = self.blocks
        return msg


# The tools and the fixed part of the prompt never change between turns, so they are kept for an hour rather than five
# minutes (Plan S 7c): the first question after a quiet spell no longer pays to re-read all of it, which is the slow one.
# (Costs 2x instead of 1.25x on the rare write; every read is still a tenth. A longer lifetime must come before a shorter.)
FIXED_CACHE = {"type": "ephemeral", "ttl": "1h"}


def convert_tools(tools: list[dict]) -> list[dict]:
    """OpenAI function tools -> Claude tools."""
    out = []
    for t in tools:
        f = t.get("function", t)
        d = {"name": f["name"], "description": f.get("description", ""),
             "input_schema": f.get("parameters") or {"type": "object", "properties": {}}}
        if t.get("cache"):  # everything up to and including this tool can be reused from Anthropic's cache
            d["cache_control"] = dict(FIXED_CACHE)
        out.append(d)
    return out


def convert_messages(messages: list[dict]) -> tuple[str | list[dict], list[dict]]:
    """OpenAI-style messages -> (system prompt, Claude messages). A system message marked "cache" makes
    the system prompt a list of blocks, with a cache point after the marked (unchanging) part."""
    system: list[str] = []
    cached: set[int] = set()
    out: list[dict] = []
    turn = -1  # where in `out` the newest thing they said is (brain._llm marks it)
    for m in messages:
        role = m.get("role")
        if role == "system":
            if m.get("cache") and m.get("content"):
                cached.add(len(system))
            system.append(m.get("content") or "")
        elif role == "tool":
            result = {"type": "tool_result", "tool_use_id": m.get("tool_call_id", ""),
                      "content": str(m.get("content") or "(no result)")}
            if m.get("image"):  # a photo of a web page (online.py "see"): Claude looks at the picture itself
                result["content"] = [{"type": "text", "text": result["content"]},
                                     {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                                  "data": m["image"]}}]
            last = out[-1] if out else None
            if last and last["role"] == "user" and isinstance(last["content"], list) \
                    and last["content"] and last["content"][0].get("type") == "tool_result":
                last["content"].append(result)  # every result for one turn goes in one message
            else:
                out.append({"role": "user", "content": [result]})
        elif role == "assistant":
            if m.get("_claude"):
                out.append({"role": "assistant", "content": m["_claude"]})
            elif m.get("tool_calls"):
                blocks: list[dict] = [{"type": "text", "text": m["content"]}] if m.get("content") else []
                for c in m["tool_calls"]:
                    try:
                        args = json.loads(c["function"].get("arguments") or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    blocks.append({"type": "tool_use", "id": c.get("id", c["function"]["name"]),
                                   "name": c["function"]["name"], "input": args})
                out.append({"role": "assistant", "content": blocks})
            elif m.get("content"):
                out.append({"role": "assistant", "content": m["content"]})
        elif m.get("content"):
            if m.get("turn"):
                turn = len(out)
            out.append({"role": "user", "content": m["content"]})
    while out and out[0]["role"] == "assistant":
        out.pop(0)  # the conversation has to start with the user
        turn -= 1
    if cached and turn >= 0:
        # The clock, weather and memories change every turn. In front of the chat they stopped any of it being reused
        # (Dec 2026: about 5,700 tokens re-read on every answer); next to the newest line, everything before is reused.
        now = "\n\n".join(t for i, t in enumerate(system) if t and i not in cached)
        system = [t for i, t in enumerate(system) if i in cached]
        cached = set(range(len(system)))
        if now:
            out[turn] = {"role": "user", "content": [
                {"type": "text", "text": f"<context>\n{now}\n</context>"},
                {"type": "text", "text": out[turn]["content"]}]}
        if turn > 0:
            out[turn - 1] = cache_last([out[turn - 1]])[0]
    if cached:
        return [{"type": "text", "text": t, **({"cache_control": dict(FIXED_CACHE)} if i in cached else {})}
                for i, t in enumerate(system) if t], out
    return "\n\n".join(s for s in system if s), out


def cache_last(msgs: list[dict]) -> list[dict]:
    """A long back-and-forth (the coder): mark the newest message so that next time everything up to it is read from
    Anthropic's cache, at a tenth of the price, instead of being paid for again on every step."""
    if not msgs:
        return msgs
    last = dict(msgs[-1])
    blocks = last["content"] if isinstance(last["content"], list) else [{"type": "text", "text": last["content"]}]
    blocks = [dict(b) for b in blocks]
    if blocks and blocks[-1].get("type") in ("text", "tool_result"):
        blocks[-1]["cache_control"] = {"type": "ephemeral"}
    last["content"] = blocks
    return msgs[:-1] + [last]


def _error_text(e: anthropic.APIStatusError) -> str:
    body = e.body if isinstance(e.body, dict) else {}
    return str((body.get("error") or {}).get("message") or e.message)


class ClaudeLLM:
    def __init__(self, settings: Settings, http_client=None):
        self.settings = settings
        self._http = http_client
        self._client: anthropic.AsyncAnthropic | None = None
        self._client_key = ""
        self.blocked_until = 0.0
        self.last_error = ""
        self.last_model = ""
        self._warmed_at = -1e9

    def has_key(self) -> bool:
        return bool(self.settings.secret("ANTHROPIC_API_KEY"))

    def ready(self) -> bool:
        return anthropic is not None and self.has_key() and time.time() >= self.blocked_until

    def model(self, tier: str) -> str:
        key = {"smart": "claude_smart_model", "judge": "claude_judge_model"}.get(tier, "claude_fast_model")
        return self.settings.get(key) or self.settings["claude_fast_model"]

    def _api(self) -> anthropic.AsyncAnthropic:
        if anthropic is None:
            raise LLMError(NOT_INSTALLED)
        key = self.settings.secret("ANTHROPIC_API_KEY")
        if not key:
            raise LLMError("No Claude API key set")
        if self._client is None or key != self._client_key:
            http = self._http
            if http is None and self.settings["warm_connections"]:
                # Keep the connection to Anthropic open for 2 minutes between requests (the usual is 5 s),
                # so the one opened when "hey buddy" is heard is still there when the question is ready.
                try:
                    import httpx2 as hx
                except ImportError:  # older SDKs use httpx
                    import httpx as hx
                http = anthropic.DefaultAsyncHttpxClient(
                    limits=hx.Limits(max_connections=20, max_keepalive_connections=5, keepalive_expiry=120))
            self._client = anthropic.AsyncAnthropic(
                api_key=key, max_retries=1, timeout=anthropic.Timeout(45.0, connect=5.0), http_client=http)
            self._client_key = key
        return self._client

    def _fail(self, e: Exception, model: str) -> LLMError:
        """Turn an API error into an LLMError, pausing Claude for a while when retrying is pointless."""
        if isinstance(e, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
            self.blocked_until = time.time() + 600
            msg = "Anthropic didn't accept the Claude key"
        elif isinstance(e, anthropic.RateLimitError):
            retry = e.response.headers.get("retry-after", "")
            self.blocked_until = time.time() + (float(retry) if retry.replace(".", "", 1).isdigit() else 20)
            msg = "Claude is rate limited"
        elif isinstance(e, anthropic.NotFoundError):
            self.blocked_until = time.time() + 600
            msg = f"Claude model {model} wasn't found; check the model name in Settings"
        elif isinstance(e, anthropic.BadRequestError) and "credit" in _error_text(e).lower():
            self.blocked_until = time.time() + 1800
            msg = "the Anthropic account has no credit left"
        elif isinstance(e, anthropic.APIStatusError):
            msg = f"Claude HTTP {e.status_code}: {_error_text(e)[:160]}"
        elif isinstance(e, anthropic.APIConnectionError):
            msg = "couldn't reach Anthropic"
        else:
            msg = str(e)
        self.last_error = msg
        log.warning("Claude (%s): %s", model, msg)
        return LLMError(msg)

    async def chat(self, messages: list[dict], *, tier: str = "fast", tools: list[dict] | None = None,
                   json_mode: bool = False, max_tokens: int = 600, temperature: float | None = None,
                   builtin_tools: list[dict] | None = None, on_text=None, kind: str = "",
                   effort: str = "", cache_tail: bool = False, model: str = "") -> ClaudeResult:
        """on_text: called with each bit of the answer's text as Claude writes it (streaming)."""
        # temperature and builtin_tools are Groq knobs; Claude only takes default sampling.
        api = self._api()
        if time.time() < self.blocked_until and self.last_error:
            raise LLMError(self.last_error)  # key rejected or out of credit: don't hammer the API
        model = model or self.model(tier)  # model: the one they chose ("use Sonnet for that"), else the tier's
        system, msgs = convert_messages(messages)
        if cache_tail:
            msgs = cache_last(msgs)
        if json_mode:
            if isinstance(system, list):
                system = system + [{"type": "text", "text": JSON_ONLY}]
            else:
                system = f"{system}\n\n{JSON_ONLY}".strip()
        params: dict = {
            "model": model,
            # Thinking counts towards max_tokens, so leave room for it on top of the reply.
            "max_tokens": max(4096, max_tokens + 2048),
            "messages": msgs,
            "output_config": {"effort": effort or EFFORT.get(tier, "low")},
        }
        if effort:
            params["max_tokens"] = max(4096, max_tokens + 2048)   # a deliberate "think a bit more" job: leave the room
        elif self.settings["fast_haiku"] and tier != "smart" and model.startswith("claude-haiku-5"):
            # Everyday answers: no thinking first (Haiku 5.x allows it off at low effort), so the first
            # word comes sooner, and a low cap since spoken answers are a sentence or two.
            params["thinking"] = {"type": "disabled"}
            params["max_tokens"] = max_tokens
        elif tier != "smart" and model.startswith("claude-sonnet-5-5"):
            # Sonnet 5.5 can't switch thinking off: between_tools means none before the first word.
            params["thinking"] = {"type": "between_tools"}
            params["max_tokens"] = max_tokens
        if system:
            params["system"] = system
        if tools:
            params["tools"] = convert_tools(tools)
        t0 = time.monotonic()
        try:
            if on_text is None:
                r = await api.messages.create(**params)
            else:
                async with api.messages.stream(**params) as stream:
                    async for event in stream:
                        if event.type == "text" and event.text:
                            on_text(event.text)
                    r = await stream.get_final_message()
        except anthropic.APIError as e:
            raise self._fail(e, model) from e
        if r.stop_reason == "refusal":
            self.last_error = "Claude declined that request"
            raise LLMError(self.last_error)
        text = "".join(b.text for b in r.content if b.type == "text").strip()
        calls = [{"id": b.id, "type": "function", "function": {"name": b.name, "arguments": json.dumps(b.input)}}
                 for b in r.content if b.type == "tool_use"]
        self.last_error = ""
        self.last_model = model
        timing.note("haiku_tokens_in", int(getattr(r.usage, "input_tokens", 0) or 0))
        timing.note("haiku_tokens_out", int(getattr(r.usage, "output_tokens", 0) or 0))
        spend.get(self.settings).record(model, r.usage.model_dump(exclude_none=True),
                                        kind or {"smart": "think", "judge": "check"}.get(tier, "talk"))
        return ClaudeResult(content=text, tool_calls=calls, model=model,
                            usage=r.usage.model_dump(exclude_none=True), ms=int((time.monotonic() - t0) * 1000),
                            blocks=[b.model_dump(exclude_none=True) for b in r.content])

    async def warm(self) -> None:
        """Open the connection to Anthropic now (when the wake word fires), not when the question's ready.
        Listing one model is free and makes the connection; it's then kept open for the real request."""
        if not self.ready() or time.monotonic() - self._warmed_at < 20:
            return
        self._warmed_at = time.monotonic()
        try:
            # Three at once, because an answer needs three at once (the answer and two "was that for me?" checks): with one
            # kept open the others had to shake hands first.
            await asyncio.gather(*(self._api().models.list(limit=1) for _ in range(3)))
        except Exception as e:  # noqa: BLE001 - only a head start; the real request still works without it
            log.debug("warming the Claude connection failed: %s", e)

    async def web_search(self, query: str, deeper: bool = False, uses: int = 0) -> str:
        """Claude's own web search, answered in a few spoken sentences. deeper: "look again, look deeper"."""
        model = self.model("smart")
        # The plain search. The newer one has Claude write code to skim the results first: slower, and on 22 Dec 2026 it
        # printed the first 1,500 letters, missed "Spain is the 2026 champion" below them and answered with 2022.
        kind = "web_search_20250305"
        msgs: list[dict] = [{"role": "user", "content": query}]
        try:
            api = self._api()
            for _ in range(3):
                r = await api.messages.create(
                    model=model, max_tokens=4096, messages=msgs,
                    system=f"{SEARCH_SYSTEM}\nToday is {datetime.now():%A %d %B %Y}. \"Last\" or \"latest\" means the most recent "
                           "one before today: search for that, with the year in it, and "
                           "don't trust what you remember. Give only the answer: never what you didn't search for.",
                    tools=[{"type": kind, "name": "web_search", "max_uses": uses or (6 if deeper else 3)}],
                    output_config={"effort": "medium" if deeper else "low"})
                spend.get(self.settings).record(model, r.usage.model_dump(exclude_none=True), "search")
                if r.stop_reason != "pause_turn":
                    break
                # A long search can pause; sending its own reply back lets it carry on.
                msgs = msgs[:1] + [{"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in r.content]}]
            found = "".join(b.text for b in r.content if b.type == "text").strip()
            return found or "The search didn't find anything useful."
        except (anthropic.APIError, LLMError) as e:
            log.info("Claude web search failed: %s", e)
            return "Web search isn't available right now."

    async def check(self) -> tuple[int | None, str]:
        """Try the key with a tiny request. Returns (status code or None, message for the user)."""
        if anthropic is None:
            return None, "Key saved, but " + NOT_INSTALLED + "."
        self.blocked_until = 0.0  # a new key gets a fresh chance
        model = self.model("fast")
        try:
            await self._api().messages.create(
                model=model, max_tokens=512, output_config={"effort": "low"},
                messages=[{"role": "user", "content": "Reply with the single word: ok"}])
        except anthropic.APIStatusError as e:
            err = self._fail(e, model)
            if e.status_code in (401, 403):
                return e.status_code, "Anthropic didn't accept that key. Copy it again (it starts with sk-ant-)."
            if "no credit" in str(err):
                return 402, ("The key works, but your Anthropic account has no credit yet. Add some at "
                             "console.anthropic.com under Billing, then click Save again.")
            if e.status_code == 404:
                return 404, f"The key works, but the model {model} wasn't found. Check the Claude model in Settings."
            return e.status_code, f"Key saved, but Claude said: {_error_text(e)[:140]}"
        except anthropic.APIConnectionError:
            return None, "Key saved, but Anthropic couldn't be reached to check it. Is the internet on?"
        self.blocked_until = 0.0
        self.last_error = ""
        return 200, "Claude key works. Buddy is ready to think."

    def status(self) -> dict:
        return {
            "key": self.has_key(),
            "fast": self.model("fast"),
            "smart": self.model("smart"),
            "paused_for": max(0, round(self.blocked_until - time.time())),
            "last_error": self.last_error or (NOT_INSTALLED if anthropic is None and self.has_key() else ""),
        }
