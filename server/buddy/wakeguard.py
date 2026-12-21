"""Stopping Buddy jumping in when nobody was talking to it (Plan A, Buddy 2).

Dec 2026: in the evenings, with the family talking or a video on, Buddy kept answering things that weren't for it
(a video said something like "hey buddy", and the rest of its sentence, about underground trains, became the question).
The log showed 97% of wake-word hits were "not sure", and every unsure one in a noisy room counted as "someone said my
name".

Three pieces live here, all plain code (no model, nothing leaves the Mac):

* `decide_wake` / `decide_words`: the rules, as pure functions, so tests and the replay of labelled decisions can run
  them without any audio.
* `Guard`: the room's mood. "We're talking" mode (by voice, for a time), company mode (lots of talk without "hey buddy"
  for a minute), video mode (talk that never stops), strikes ("not you", or being stopped within a few seconds) and
  evenings. Any of these makes Buddy strict: only a clear "hey buddy" wakes it, and it only keeps listening after an
  answer when it asked a question.
* `WakeLog`: every decision with its reason, in data/wake_log.jsonl (this Mac only, never the repo), so "why did you
  answer that?" has a true answer and the /wakes page can be labelled ("for Buddy" / "wasn't").
"""
from __future__ import annotations

import json
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import intents

SURE = 0.8                 # a clear "hey buddy" (the wake_sure_threshold setting overrides it)
QUIET_UNSURE_MIN = 0.5     # strict mode: an unsure wake in a quiet moment still gets a silent listen above this
EVENING_UNSURE_MIN = 0.3   # after 18:00 the faintest hits are ignored
TALK_WINDOW_S = 60.0       # how far back the room's talk is measured
COMPANY_FRACTION = 0.30    # talking for a third of the last minute without "hey buddy": people are chatting
MEDIA_FRACTION = 0.78      # talk with almost no gaps for a minute: a video, the TV, the radio
COMPANY_HOLD_S = 600.0     # company mode lasts ten minutes after the talk dies down
MEDIA_HOLD_S = 120.0
STRIKE_HOLD_S = 1800.0     # "not you": strict for half an hour (longer for each extra strike)
CUT_OFF_S = 7.0            # stopped this soon after it began working on an answer: it shouldn't have answered
MIDDLE_WORDS = 4           # "hey buddy" with this many words before it was said mid-sentence
SHORT_COMMAND = 9          # an unknown voice in strict mode: a clear "hey buddy" and at most this many words


def evening(now: float, start: int = 18, end: int = 6) -> bool:
    """Inside the evening hours (the same ones as the quiet sounds: evening_quiet_from/until). start == end: never."""
    if start == end:
        return False
    h = datetime.fromtimestamp(now).hour
    return (h >= start or h < end) if start > end else start <= h < end


@dataclass
class Mood:
    """What the Guard says about the room right now."""
    strict: bool = False
    manual: bool = False          # "we're talking" mode: only a clear "hey buddy" from a voice Buddy knows
    why: str = ""                 # in words: "you asked me to keep quiet", "people are chatting", ...
    evening: bool = False


def decide_wake(score: float, quiet: bool, mood: Mood, *, sure_at: float = SURE, speaking: bool = False,
                music: bool = False) -> tuple[str, str]:
    """What to do the moment the wake detector fires. Returns (action, reason):
    "wake" (light and noise, listen), "listen_wake" (silent: the words must say "hey buddy"),
    "listen_unsure" (silent: the words must START with "hey buddy"), "listen_context" (silent: a clear "hey buddy"
    in a noisy room, the words decide), or "ignore"."""
    sure = score >= sure_at
    if speaking:
        return ("wake", "a clear \"hey buddy\" while I was talking") if sure else ("ignore", "my own voice")
    if mood.manual and not sure:
        return "ignore", f"not a clear \"hey buddy\" ({score:.2f}) and {mood.why}"
    if sure:
        if quiet or music:
            return "wake", f"a clear \"hey buddy\" ({score:.2f})" + (" in a quiet room" if quiet else " over music")
        return "listen_context", f"a clear \"hey buddy\" ({score:.2f}), but the room wasn't quiet"
    if mood.strict:
        if quiet and score >= QUIET_UNSURE_MIN:
            return "listen_unsure", f"not sure ({score:.2f}), {mood.why}, so the words must start with \"hey buddy\""
        return "ignore", f"not sure ({score:.2f}) and {mood.why}"
    if mood.evening and score < EVENING_UNSURE_MIN:
        return "ignore", f"a faint maybe ({score:.2f}) in the evening"
    if quiet:
        return "listen_wake", f"not sure ({score:.2f}) in a quiet room, so I listened to check the words"
    # Plan A step 1: an unsure hit in a noisy room is no longer "someone said my name".
    return "listen_unsure", f"not sure ({score:.2f}) in a noisy room, so the words must start with \"hey buddy\""


_WAKE_WORD = re.compile(r"\b(?:(?:hey|hay|hi|ok|okay|oi|yo|a|hello)[\s,.!]+)?(?:budd\w*|bod(?:y|ie|i)?|bud|buddha|"
                        r"birdie|bodhi|buddie)\b|\b(?:hey|hi|hay|ok|okay)[\s,.!]+(?:buggy|bubby|puddy)\b", re.I)


def wake_position(text: str) -> str:
    """Where "hey buddy" is in what was heard: "start", "end", "middle", or "none"."""
    t = (text or "").strip()
    if not t:
        return "none"
    if intents.has_wake(t):
        return "start"
    m = None
    for m in _WAKE_WORD.finditer(t):
        before = len(t[:m.start()].split())
        after = len(re.findall(r"[a-z0-9']+", t[m.end():], re.I))
        if before < 2:
            return "start"
        if after == 0:
            return "end"
    if m is None:
        return "none"
    return "middle"


def decide_words(kind: str, text: str, *, known_voice: bool | None = None, mood: Mood | None = None) -> tuple[str, str]:
    """After a silent listen, from the words alone: ("answer" | "ignore" | "judge", reason).
    kind is the listen's kind: "unsure", "wake" or "context"."""
    mood = mood or Mood()
    t = (text or "").strip()
    if not t:
        return "ignore", "no words"
    pos = wake_position(t)
    rest = intents.strip_wake(t) if pos == "start" else t
    if mood.strict and known_voice is False and pos == "start" and len(rest.split()) > SHORT_COMMAND:
        return "ignore", "a voice I don't know, with a long sentence, while I'm being careful"
    if mood.manual and known_voice is False:
        return "ignore", f"a voice I don't know, and {mood.why}"
    if kind == "unsure":
        if pos == "start" and rest:
            return "answer", "the words started with \"hey buddy\""
        if pos == "start":
            return "answer", "just \"hey buddy\", so I listened for the question"
        return "ignore", ("\"hey buddy\" was in the middle of a sentence" if pos == "middle" else
                          "the words didn't start with \"hey buddy\"")
    if kind == "wake":
        if pos == "start":
            return "answer", "the words started with \"hey buddy\""
        return "judge", "the words didn't start with \"hey buddy\", so I checked whether they were for me"
    if kind == "context":
        if pos == "middle" and len(t[:_first_wake(t)].split()) >= MIDDLE_WORDS:
            return "ignore", "\"hey buddy\" came in the middle of a long sentence (a video or people talking)"
        if pos in ("start", "end"):
            return "answer", f"\"hey buddy\" was at the {pos} of what was said"
        return ("ignore", "the wake word wasn't in the words, and I'm being careful") if mood.strict else \
            ("judge", "the wake word wasn't in the words, so I checked whether it was for me")
    return "judge", "checked the words"


def _first_wake(t: str) -> int:
    m = _WAKE_WORD.search(t)
    return m.start() if m else 0


# ---------- the room's mood ----------
class Guard:
    def __init__(self, settings=None, clock=time.time):
        self.settings = settings
        self.clock = clock
        self.manual_until = 0.0
        self.manual_why = ""
        self.company_until = 0.0
        self.media_until = 0.0
        self.strikes: list[float] = []
        self._talk: deque[tuple[float, float]] = deque()   # (time, seconds of speech in that slice)
        self._heard: deque[tuple[float, float]] = deque()  # (time, seconds of audio in that slice)
        self.mac_video_until = 0.0  # the Mac itself is playing a video (macmedia.py)
        self.mac_video_what = ""
        self.mac_is_call = False
        self.answer_began = 0.0     # when Buddy started answering something
        self.answer_kind = ""       # how that answer came about: "wake", "follow-up", "context", "unsure"...

    def _get(self, key: str, default):
        try:
            v = self.settings.get(key, default) if self.settings is not None else default
        except Exception:  # noqa: BLE001
            v = default
        return default if v is None else v

    # ----- what's said to it -----
    def quiet_mode(self, minutes: float = 60, why: str = "you asked me to keep quiet") -> None:
        self.manual_until = self.clock() + max(5.0, min(minutes, 12 * 60)) * 60
        self.manual_why = why

    def end_quiet(self) -> bool:
        was = self.manual_until > self.clock() or self.company_until > self.clock() or self.strike_active()
        self.manual_until = self.company_until = self.media_until = 0.0
        self.strikes.clear()
        return was

    def strike(self, why: str = "") -> int:
        now = self.clock()
        self.strikes = [t for t in self.strikes if now - t < 4 * 3600] + [now]
        return len(self.strikes)

    def strike_active(self) -> bool:
        if not self.strikes:
            return False
        hold = STRIKE_HOLD_S * min(len(self.strikes), 3)
        return self.clock() - self.strikes[-1] < hold

    # ----- what the room sounds like (fed with every slice of audio while Buddy is idle) -----
    def feed(self, seconds: float, speech: bool) -> None:
        now = self.clock()
        self._heard.append((now, seconds))
        self._talk.append((now, seconds if speech else 0.0))
        while self._heard and now - self._heard[0][0] > TALK_WINDOW_S:
            self._heard.popleft()
            self._talk.popleft()
        heard = sum(s for _, s in self._heard)
        if heard < TALK_WINDOW_S * 0.8:
            return                      # not enough of the last minute heard to judge
        frac = sum(s for _, s in self._talk) / heard
        if frac >= MEDIA_FRACTION:
            self.media_until = now + MEDIA_HOLD_S
        if frac >= COMPANY_FRACTION and self._get("auto_company", True):
            self.company_until = now + COMPANY_HOLD_S

    MAC_VIDEO_HOLD_S = 45.0  # checked every 15 s: a missed check or two doesn't flip it back

    def mac_video(self, what: str, call: bool = False) -> None:
        """What the Mac says is playing a video, or holding a call if call is true ("" = nothing)."""
        if what:
            self.mac_video_until = self.clock() + self.MAC_VIDEO_HOLD_S
            self.mac_video_what, self.mac_is_call = what, call

    def talk_fraction(self) -> float:
        heard = sum(s for _, s in self._heard)
        return sum(s for _, s in self._talk) / heard if heard else 0.0

    def woke(self) -> None:
        """A real "hey buddy": the talk before it was (at least partly) for Buddy, so start counting afresh."""
        self._talk.clear()
        self._heard.clear()

    # ----- the result -----
    def mood(self) -> Mood:
        now = self.clock()
        ev = bool(self._get("strict_evenings", True)) and evening(
            now, int(self._get("evening_quiet_from", 18)), int(self._get("evening_quiet_until", 6)))
        if self.manual_until > now:
            return Mood(True, True, self.manual_why or "you asked me to keep quiet", ev)
        if self.strike_active():
            return Mood(True, False, "I answered something that wasn't for me a little while ago", ev)
        if self.mac_video_until > now:
            return Mood(True, False, ("you're on a call" if self.mac_is_call else "the Mac is playing a video")
                        + (f" ({self.mac_video_what})" if self.mac_video_what else ""), ev)
        if self.media_until > now:
            return Mood(True, False, "it sounds like a video or the TV is on", ev)
        if self.company_until > now:
            return Mood(True, False, "it sounds like people are chatting", ev)
        return Mood(False, False, "", ev)

    def answering(self, kind: str) -> None:
        self.answer_began = self.clock()
        self.answer_kind = kind

    def stopped_soon(self) -> bool:
        """Stopped ("off", "stop", "shush") within a few seconds of starting an answer it chose to give by itself."""
        return (self.clock() - self.answer_began < CUT_OFF_S and self.answer_kind in ("follow-up", "context", "unsure",
                                                                                     "wake-check"))

    def status_text(self) -> str:
        m = self.mood()
        now = self.clock()
        if m.manual:
            mins = max(1, round((self.manual_until - now) / 60))
            return (f"I'm in quiet mode for about {mins} more minute{'s' if mins != 1 else ''}: only a clear "
                    "\"hey buddy\" from a voice I know wakes me. Say \"normal mode\" to end it.")
        if m.strict:
            return f"I'm being careful because {m.why}: only a clear \"hey buddy\" wakes me for now."
        return "I'm listening normally for \"hey buddy\"" + (", a bit more carefully because it's the evening." if m.evening else ".")


# ---------- the record ----------
class WakeLog:
    """data/wake_log.jsonl: one line per decision, and "update" lines that add to it (words, outcome, label)."""
    MAX_BYTES = 3_000_000
    KEEP = 4000

    def __init__(self, data_dir):
        self.path = Path(data_dir) / "wake_log.jsonl"
        self._lock = threading.Lock()
        self._recent: dict[str, dict] = {}
        self._order: deque[str] = deque(maxlen=400)
        self._n = 0
        self._load()

    def _load(self) -> None:
        for e in self._read_all()[-400:]:
            self._remember(e)

    def _read_all(self) -> list[dict]:
        out: dict[str, dict] = {}
        try:
            lines = self.path.read_text().splitlines()
        except OSError:
            return []
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if "update" in e:
                if e.get("id") in out:
                    out[e["id"]].update(e["update"])
            elif e.get("id"):
                out[e["id"]] = e
        return list(out.values())

    def _remember(self, e: dict) -> None:
        if e["id"] not in self._recent:
            self._order.append(e["id"])
        self._recent[e["id"]] = e
        while len(self._recent) > self._order.maxlen:
            self._recent.pop(next(iter(self._recent)), None)

    def _write(self, obj: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a") as f:
                f.write(json.dumps(obj) + "\n")
            if self.path.stat().st_size > self.MAX_BYTES:
                keep = self._read_all()[-self.KEEP:]
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text("".join(json.dumps(e) + "\n" for e in keep))
                tmp.replace(self.path)
        except OSError:
            pass

    def add(self, **entry) -> str:
        with self._lock:
            self._n += 1
            entry.setdefault("t", round(time.time(), 2))
            entry["id"] = f"{int(entry['t'] * 1000):x}{self._n % 1000:03d}"
            self._remember(dict(entry))
            self._write(entry)
            return entry["id"]

    MISSED_WINDOW_S = 30.0

    def update(self, wid: str, **fields) -> None:
        if not wid:
            return
        with self._lock:
            if wid in self._recent:
                self._recent[wid].update(fields)
            self._write({"id": wid, "update": fields})
            if fields.get("answered") and fields.get("known_voice"):
                self._mark_missed(wid)

    def _mark_missed(self, wid: str) -> None:
        """A voice Buddy knows got an answer: the "hey buddy"s it let go just before (no words, ignored, rejected)
        were most likely the same person trying first. Marked, so the /wakes page can count the misses (Dec 2026: it
        took eight tries one morning, and nothing recorded that anything had gone wrong)."""
        e = self._recent.get(wid)
        if not e:
            return
        t = float(e.get("t") or 0)
        for other in list(self._recent.values()):
            ot = float(other.get("t") or 0)
            if other is e or not (t - self.MISSED_WINDOW_S <= ot < t) or other.get("answered"):
                continue
            if other.get("kind") in ("follow-up", "soft") or other.get("label") or other.get("missed"):
                continue
            if other.get("known_voice") is False:
                continue  # someone else's voice: not a miss
            other["missed"] = True
            self._write({"id": other["id"], "update": {"missed": True}})

    def missed(self, since: float = 0.0) -> list[dict]:
        return [e for e in self._recent.values() if e.get("missed") and float(e.get("t") or 0) >= since]

    def get(self, wid: str) -> dict | None:
        return self._recent.get(wid)

    def recent(self, n: int = 50) -> list[dict]:
        ids = list(self._order)[-n:]
        return [self._recent[i] for i in reversed(ids) if i in self._recent]

    def last_answered(self) -> dict | None:
        for e in self.recent(400):
            if e.get("answered"):
                return e
        return None

    def label(self, wid: str, for_buddy: bool) -> bool:
        if wid not in self._recent and not any(e.get("id") == wid for e in self._read_all()):
            return False
        self.update(wid, label="for_buddy" if for_buddy else "not_for_buddy")
        return True

    def labelled(self) -> list[dict]:
        return [e for e in self._read_all() if e.get("label")]


def why_text(e: dict | None) -> str:
    """"Why did you answer that?", from the record."""
    if not e:
        return "I haven't answered anything I wasn't sure about lately, so there's nothing to explain."
    heard = e.get("words") or ""
    said = f'You said "{heard}". ' if heard else ""
    reason = e.get("why") or e.get("reason") or "I thought it was for me"
    return f"{said}I answered because {reason}."


def report(entries: list[dict], sure_at: float = SURE) -> dict:
    """Run labelled decisions through today's rules: how many would still be answered wrongly, and how many real
    calls would be missed. For `python -m buddy.wakeguard` (the user's own data; it stays on the Mac)."""
    wrong = missed = right = 0
    for e in entries:
        if e.get("kind") == "follow-up":
            continue
        mood = Mood(bool(e.get("strict")), bool(e.get("manual")), e.get("mood") or "", bool(e.get("evening")))
        action, _ = decide_wake(float(e.get("score") or 0), bool(e.get("quiet")), mood, sure_at=sure_at)
        answer = action == "wake"
        if action.startswith("listen"):
            kind = action.split("_", 1)[1]
            verdict, _ = decide_words(kind, e.get("words") or "", known_voice=e.get("known_voice"), mood=mood)
            answer = verdict == "answer" or (verdict == "judge" and bool(e.get("answered")))
        wanted = e.get("label") == "for_buddy"
        if answer and not wanted:
            wrong += 1
        elif wanted and not answer:
            missed += 1
        else:
            right += 1
    return {"labelled": len(entries), "right": right, "false_answers": wrong, "missed_calls": missed}


if __name__ == "__main__":  # python -m buddy.wakeguard: how the labelled decisions fare under today's rules
    import os
    data = os.environ.get("BUDDY_DATA_DIR") or str(Path(__file__).resolve().parents[1] / "data")
    print(json.dumps(report(WakeLog(data).labelled()), indent=2))
