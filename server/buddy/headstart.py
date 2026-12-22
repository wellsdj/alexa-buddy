"""A head start on the answer.

Buddy waits about half a second of quiet to be sure they've finished talking. The words are usually written down well
before that, so Claude can begin on them during the wait. If they carry on talking, or the final words come out
different, or anything else about the question changed, what was begun is thrown away unheard: it is used only when it is
the answer to exactly the same question (same words, same chat, same tools, same model).

Nothing is done early, only thought about: a tool Claude asks for runs later, in the ordinary turn.
"""
from __future__ import annotations

import asyncio
import json


def fingerprint(messages: list[dict], tools: list[dict], tier: str, model: str) -> str:
    return json.dumps([messages, [t["function"]["name"] for t in tools], tier, model], sort_keys=True, default=str)


class HeadStart:
    def __init__(self, key: str, ask):
        """ask(on_text) -> coroutine: the call to Claude."""
        self.key = key
        self.early: list[str] = []      # words that came before the turn picked this up
        self.tap = None
        self.task = asyncio.get_running_loop().create_task(ask(self._feed))
        self.task.add_done_callback(lambda t: t.cancelled() or t.exception())  # (a failed head start is nobody's problem)

    def _feed(self, delta: str) -> None:
        if self.tap is None:
            self.early.append(delta)
        else:
            self.tap(delta)

    def take(self, key: str, tap) -> "asyncio.Task | None":
        """The same question after all? Then its words flow to tap from here on. Otherwise it's dropped."""
        if key != self.key or self.task.cancelled() or (self.task.done() and self.task.exception()):
            self.drop()
            return None
        for delta in self.early:
            if tap:
                tap(delta)
        self.early = []
        self.tap = tap or (lambda delta: None)
        return self.task

    def drop(self) -> None:
        if not self.task.done():
            self.task.cancel()
