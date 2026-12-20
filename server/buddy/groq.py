"""Groq: a free, fast helper for SMALL, NON-PERSONAL text jobs, so Claude's money goes on the real thinking.

Groq runs open-source models on its own chips and has a free plan with daily limits. Buddy uses it only for small
jobs where the words sent are harmless: wording a weather line, a one-sentence news summary, tidying a list of
public headlines. It never gets memories, contacts, school or homework details. One exception, the owner's own choice
(Dec 2026): the "was that said to Buddy?" yes/no check (listening.py), which sends the sentence heard and the last few
lines of the chat (setting judge_on_groq; off sends it to Claude again).
(Nothing here decides that: whoever calls `small_text` is responsible for sending only harmless text.)

Safety nets, all automatic:
  * a daily call cap (`groq_daily_calls`), counted on disk, so the free plan is never leaned on too hard;
  * when Groq says no (key rejected, rate limit, down, out of calls) it pauses for a while and Buddy quietly
    carries on with Claude's fast model instead;
  * every call is counted in the cost meter as kind "groq", at no cost on the free plan.
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import date
from pathlib import Path

import httpx

from .config import Settings
from .llm import LLMError

log = logging.getLogger("buddy.groq")

BASE = "https://api.groq.com/openai/v1"


class GroqLLM:
    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None):
        self.settings = settings
        self._http = http
        self._own: httpx.AsyncClient | None = None
        self.blocked_until = 0.0
        self.last_error = ""
        self._usage_path = Path(settings.data_dir) / "groq-usage.json"
        self._day = ""
        self._calls = 0
        self._load()

    # ---- counting ----
    @staticmethod
    def _today() -> str:
        return date.today().isoformat()

    def _load(self) -> None:
        try:
            d = json.loads(self._usage_path.read_text())
            self._day, self._calls = str(d.get("day", "")), int(d.get("calls", 0))
        except (OSError, ValueError, TypeError):
            self._day, self._calls = "", 0

    def calls_today(self) -> int:
        if self._day != self._today():
            self._day, self._calls = self._today(), 0
        return self._calls

    def _count(self) -> None:
        self.calls_today()
        self._calls += 1
        try:
            self._usage_path.write_text(json.dumps({"day": self._day, "calls": self._calls}))
        except OSError:
            pass

    # ---- state ----
    def has_key(self) -> bool:
        return bool(self.settings.secret("GROQ_API_KEY"))

    def ready(self) -> bool:
        return (bool(self.settings["groq_enabled"]) and self.has_key() and time.time() >= self.blocked_until
                and self.calls_today() < int(self.settings["groq_daily_calls"]))

    def status(self) -> dict:
        return {"enabled": bool(self.settings["groq_enabled"]), "key": self.has_key(), "ready": self.ready(),
                "calls_today": self.calls_today(), "daily_cap": int(self.settings["groq_daily_calls"]),
                "model": self.settings["groq_model"], "last_error": self.last_error}

    def _client(self) -> httpx.AsyncClient:
        if self._http is not None:
            return self._http
        if self._own is None:
            self._own = httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0))
        return self._own

    def _headers(self) -> dict:
        return {"Authorization": "Bearer " + self.settings.secret("GROQ_API_KEY"), "Content-Type": "application/json"}

    def _pause(self, status: int, headers) -> str:
        if status in (401, 403):
            self.blocked_until = time.time() + 600
            return "Groq didn't accept the key"
        if status == 429:
            retry = str(headers.get("retry-after", ""))
            self.blocked_until = time.time() + (min(float(retry), 3600) if retry.replace(".", "", 1).isdigit() else 60)
            return "Groq's free limit was reached for now"
        if status == 404:
            self.blocked_until = time.time() + 600
            return f"Groq model {self.settings['groq_model']} wasn't found; change it in Settings"
        self.blocked_until = time.time() + 30
        return f"Groq HTTP {status}"

    # ---- the one thing it does ----
    async def small(self, system: str, prompt: str, *, max_tokens: int = 200, model: str = "", effort: str = "low") -> str:
        """One small text job. Raises LLMError if Groq can't do it right now (the caller then uses Claude)."""
        if not self.ready():
            raise LLMError(self.last_error or "Groq isn't available")
        model = model or str(self.settings["groq_model"])
        body = {"model": model, "max_tokens": max_tokens, "temperature": 0.7,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]}
        if model.startswith("openai/gpt-oss"):
            # A thinking model: think only a little, and keep the thinking out of the reply (it counts as tokens).
            body.update(reasoning_effort=effort, include_reasoning=False, max_tokens=max(max_tokens, 400))
        try:
            r = await self._client().post(f"{BASE}/chat/completions", headers=self._headers(), json=body)
        except httpx.HTTPError as e:
            self.blocked_until = time.time() + 30
            self.last_error = "couldn't reach Groq"
            raise LLMError(self.last_error) from e
        if r.status_code != 200:
            self.last_error = self._pause(r.status_code, r.headers)
            log.warning("Groq: %s", self.last_error)
            raise LLMError(self.last_error)
        try:
            data = r.json()
            text = re.sub(r"<think>.*?</think>", "", data["choices"][0]["message"]["content"] or "", flags=re.S).strip()
            usage = data.get("usage") or {}
        except (ValueError, KeyError, IndexError, TypeError) as e:
            self.last_error = "Groq sent something unreadable"
            raise LLMError(self.last_error) from e
        self._count()
        self.last_error = ""
        try:
            from . import spend
            spend.get(self.settings).record("groq/" + model, {"input_tokens": usage.get("prompt_tokens", 0),
                                                              "output_tokens": usage.get("completion_tokens", 0)}, "groq")
        except Exception:  # noqa: BLE001 - counting must never break an answer
            pass
        if not text:
            raise LLMError("Groq sent an empty answer")
        return text

    async def check(self) -> tuple[int | None, str]:
        """Try the key by asking Groq for its model list (no tokens used). Returns (status, message for the user)."""
        self.blocked_until = 0.0
        try:
            r = await self._client().get(f"{BASE}/models", headers=self._headers())
        except httpx.HTTPError:
            return None, "Key saved, but Groq couldn't be reached to check it. Is the internet on?"
        if r.status_code in (401, 403):
            self.last_error = "Groq didn't accept the key"
            return r.status_code, "Groq didn't accept that key. Copy it again (it starts with gsk_)."
        if r.status_code != 200:
            return r.status_code, f"Key saved, but Groq said HTTP {r.status_code}."
        self.last_error = ""
        want = str(self.settings["groq_model"])
        try:
            ids = [m.get("id") for m in r.json().get("data", [])]
        except (ValueError, AttributeError):
            ids = []
        if ids and want not in ids:
            return 404, (f"The key works, but the model {want} isn't on your Groq list. Pick one of: "
                         + ", ".join(sorted(i for i in ids if i)[:8]) + ".")
        return 200, "Groq key works."


async def small_text(groq: GroqLLM, claude, system: str, prompt: str, *, max_tokens: int = 200,
                     kind: str = "small") -> tuple[str, str]:
    """A small, harmless text job: Groq if it's free to use right now, else Claude's fast model.

    Returns (text, who) where who is "groq" or "claude". Raises LLMError only if neither can do it.
    """
    if groq is not None and groq.ready():
        try:
            return await groq.small(system, prompt, max_tokens=max_tokens), "groq"
        except LLMError as e:
            log.info("Groq couldn't do a small job (%s); using Claude instead", e)
    if claude is None or not claude.ready():
        raise LLMError("neither Groq nor Claude is available")
    res = await claude.chat([{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                            tier="fast", max_tokens=max_tokens, kind=kind)
    return (res.content or "").strip(), "claude"
