"""A daily "anything new in AI?" line that costs no tokens.

Plain code (no Claude, no Groq) looks at free public lists once a day:
  * Hugging Face's public model list, newest first, for a watchlist of makers (DeepSeek, Qwen, Meta, Google, ...);
  * the list of Claude models your Anthropic key can use (it needs no credit to read);
  * the list of models on Groq, if there's a Groq key.
It compares with what it saw yesterday and keeps only what's NEW and recent. Nothing new = Buddy says nothing.
At most three short sentences a day. The first ever run only learns what exists, so you aren't told about 50 old models.

What it can't see: closed models from makers that don't publish a list (so a brand-new ChatGPT or Gemini release
isn't covered, only open-weight models, new Claude models and new models on Groq).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

log = logging.getLogger("buddy.ainews")

HF = "https://huggingface.co/api/models"
ANTHROPIC_MODELS = "https://api.anthropic.com/v1/models"
GROQ_MODELS = "https://api.groq.com/openai/v1/models"

# Hugging Face account name -> how Buddy says it
MAKERS = {"deepseek-ai": "DeepSeek", "Qwen": "Qwen", "meta-llama": "Meta", "google": "Google",
          "mistralai": "Mistral", "openai": "OpenAI", "xai-org": "xAI", "moonshotai": "Moonshot",
          "zai-org": "Z.ai", "microsoft": "Microsoft"}
RECENT_DAYS = 14
MAX_SENTENCES = 3
# Re-packaged or helper files, not a new model: skipped.
NOISE = re.compile(r"(gguf|awq|gptq|bnb|mlx|quant|int4|int8|fp8|fp4|onnx|lora|adapter|eagle|draft|embedding|"
                   r"rerank|tokenizer|siglip|clip|whisper|-base$)", re.I)


def _name(model_id: str) -> str:
    return model_id.split("/", 1)[-1]


def _age_days(iso: str, now: datetime) -> float:
    try:
        when = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return 9999.0
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (now - when).total_seconds() / 86400


class AiNews:
    def __init__(self, settings, http: httpx.AsyncClient | None = None):
        self.settings = settings
        self._http = http
        self._own: httpx.AsyncClient | None = None
        self.path = Path(settings.data_dir) / "ai-news.json"
        self.state = self._load()

    # ---- saved state ----
    def _load(self) -> dict:
        try:
            d = json.loads(self.path.read_text())
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        for k in ("seen", "seen_claude", "seen_groq"):
            self.state[k] = list(self.state.get(k, []))[-2500:]
        try:
            self.path.write_text(json.dumps(self.state, indent=1))
        except OSError as e:
            log.warning("couldn't save AI news state: %s", e)

    def _client(self) -> httpx.AsyncClient:
        if self._http is not None:
            return self._http
        if self._own is None:
            self._own = httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=5.0))
        return self._own

    # ---- looking ----
    async def _hf(self, author: str) -> list[dict]:
        try:
            r = await self._client().get(HF, params={"author": author, "sort": "createdAt", "direction": "-1",
                                                     "limit": "8"})
            r.raise_for_status()
            data = r.json()
            return data if isinstance(data, list) else []
        except (httpx.HTTPError, ValueError) as e:
            log.debug("AI news: couldn't read %s: %s", author, e)
            return []

    async def _ids(self, url: str, headers: dict) -> list[dict]:
        try:
            r = await self._client().get(url, headers=headers)
            r.raise_for_status()
            return list(r.json().get("data", []))
        except (httpx.HTTPError, ValueError, AttributeError) as e:
            log.debug("AI news: couldn't read %s: %s", url, e)
            return []

    async def refresh(self, now: datetime | None = None) -> list[str]:
        """Look once. Saves and returns today's short sentences (empty if nothing is new)."""
        now = now or datetime.now(timezone.utc)
        first = "seen" not in self.state
        seen = set(self.state.get("seen", []))
        lines: list[str] = []

        results = await asyncio.gather(*(self._hf(a) for a in MAKERS))
        for author, models in zip(MAKERS, results):
            fresh = []
            for m in models:
                mid = m.get("id") or m.get("modelId") or ""
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                if (NOISE.search(_name(mid)) or _age_days(m.get("createdAt", ""), now) > RECENT_DAYS):
                    continue
                fresh.append(_name(mid))
            if fresh and not first:
                maker = MAKERS[author]
                lines.append(f"{maker} released {fresh[0]}." if len(fresh) == 1 else
                             f"{maker} released {len(fresh)} new models, including {fresh[0]}.")
        self.state["seen"] = sorted(seen)

        akey = self.settings.secret("ANTHROPIC_API_KEY")
        if akey:
            models = await self._ids(ANTHROPIC_MODELS, {"x-api-key": akey, "anthropic-version": "2023-06-01"})
            ids = {m.get("id", ""): m.get("display_name") or m.get("id", "") for m in models if m.get("id")}
            old = set(self.state.get("seen_claude", []))
            if ids:
                if "seen_claude" in self.state:
                    new = [n for i, n in ids.items() if i not in old]
                    if new:
                        lines.append(f"Anthropic has a new model: {new[0]}.")
                self.state["seen_claude"] = sorted(set(ids) | old)
        gkey = self.settings.secret("GROQ_API_KEY")
        if gkey:
            models = await self._ids(GROQ_MODELS, {"Authorization": "Bearer " + gkey})
            ids = {m.get("id", "") for m in models if m.get("id")}
            old = set(self.state.get("seen_groq", []))
            if ids:
                if "seen_groq" in self.state:
                    new = sorted(i for i in ids if i not in old and not NOISE.search(i))
                    if new:
                        lines.append(f"Groq now has {_name(new[0])}.")
                self.state["seen_groq"] = sorted(ids | old)

        today = now.astimezone().date().isoformat()
        self.state.update({"headlines": lines[:MAX_SENTENCES], "day": today, "checked": time.time(), "learning": first})
        if lines:
            self.state["said_day"] = ""  # new news: it's still to be said
        self._save()
        return self.state["headlines"]

    # ---- saying ----
    def pending(self, today: str) -> str:
        """What to say today without being asked, or "" (nothing new, or already said today)."""
        if self.state.get("day") != today or self.state.get("said_day") == today:
            return ""
        lines = self.state.get("headlines") or []
        return ("Quick AI news. " + " ".join(lines)) if lines else ""

    def mark_said(self, today: str) -> None:
        self.state["said_day"] = today
        self._save()

    async def spoken(self, now: datetime | None = None) -> str:
        """The answer to "anything new in AI?": looks again if the last look was more than 6 hours ago."""
        if time.time() - float(self.state.get("checked", 0)) > 6 * 3600:
            await self.refresh(now)
        lines = self.state.get("headlines") or []
        if lines:
            return "Here's what's new. " + " ".join(lines)
        if self.state.get("learning") or not self.state.get("checked"):
            return "I've only just started keeping watch, so I'll tell you about anything new from now on."
        return "Nothing new from the big model makers since I last looked."
