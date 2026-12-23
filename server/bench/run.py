"""Buddy's benchmark: the score out of 100 that says whether Buddy is getting better.

    cd server && ~/Buddy/server/.venv/bin/python -m bench.run               # free: recorded Claude replies
    ... -m bench.run --live 0.20      # may spend up to $0.20 on replies that aren't recorded yet (or are out of date)
    ... -m bench.run --only tv,plan   # some of it;  --show for every answer;  --save "what changed" to keep the score

It is the real Buddy: a Mac voice speaks each question, the sound goes in 20 ms at a time as from the desk unit, and
Buddy's own ears, end-of-speech wait, voice recognition, judge, rules, Claude (recorded, at its true speed: cassette.py)
do the rest. Not covered, and said so: the wake word, how the voice sounds (a tone stands in, at its real speed), Wi-Fi
and the radio.

Points per turn: did it do the right thing (50), how soon it began to answer (30), how it said it (20).
Speed: all the points at 1.0 s or less, 80% at the 1.5 s goal, none at 3 s. A wrong answer earns no speed points."""
from __future__ import annotations

import argparse
import asyncio
import contextvars
import hashlib
import json
import logging
import re
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import httpx2
import numpy as np

from .cassette import Cassette, case as current

LIVE = Path.home() / "Buddy/server/data"  # voices, the Claude key and the recordings (never in the repo)
UK = ZoneInfo("Europe/London")
START = datetime(2026, 12, 15, 16, 5, tzinfo=UK)  # every conversation begins here: a Tuesday, five past four
GOAL_S, BEST_S, WORST_S = 1.5, 1.0, 3.0
FRAME = 320

_real_time, _mono = time.time, time.monotonic


def _bench_time() -> float:
    began = current.get().get("began")
    return _real_time() if began is None else START.timestamp() + _mono() - began + current.get().get("skip", 0.0)


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime.fromtimestamp(_bench_time(), tz)


def freeze() -> None:
    """Each conversation has its own clock, and the same ids every time, so recordings stay good."""
    time.time = _bench_time
    from types import SimpleNamespace as NS
    from buddy import floor, timing

    def clean():  # the speaking queue starts from an empty context: it still has to know what time it is in here
        ctx = contextvars.copy_context()
        ctx.run(timing.current.set, None)
        return ctx
    floor.contextvars = NS(ContextVar=contextvars.ContextVar, Context=clean)
    for name, m in list(sys.modules.items()):
        if name.startswith("buddy.") and getattr(m, "datetime", None) is datetime:
            m.datetime = _Clock
    from buddy import alarms

    def token_hex(n=2):
        c = current.get()
        c["ids"] = c.get("ids", 0) + 1
        return hashlib.sha1(f"{c.get('id')}{c['ids']}".encode()).hexdigest()[: 2 * n]
    alarms.secrets = SimpleNamespace(token_hex=token_hex)


LEARN = ("When I was little we used to drive to the seaside every August and argue about who sat by the window the whole way there.",
         "I still need to finish my homework, tidy my room, find my football boots and then ring my gran before supper.",
         "There's a film on later that everybody at school keeps talking about, but I'm not sure it's really my sort of thing.",
         "Last week the train was so late that we ended up walking home along the towpath in the rain, which was actually quite nice.",
         "If you had to pick one thing to eat for the rest of your life, what would it be, and would you get bored of it?",
         "My favourite part of the day is probably just after breakfast, when the house is quiet and nobody wants anything from me.",
         "I'd like to learn how to play the piano properly one day, although I never seem to find the time to practise.",
         "The shop on the corner sells the best sandwiches in town, but you have to get there before the queue starts.",
         "Honestly, I think the second one was better than the first, because the story made sense and the ending wasn't rushed.")


class Voices:
    """The people in the room. Alan is "me" (Buddy has learnt him); Cori is the television."""

    def __init__(self, cache: Path):
        self.cache, self.loaded = cache, {}
        cache.mkdir(parents=True, exist_ok=True)

    def say(self, who: str, text: str) -> np.ndarray:
        from piper import PiperVoice
        from piper.config import SynthesisConfig
        from buddy.audio import resample
        f = self.cache / (hashlib.sha1(f"{who}|{text}".encode()).hexdigest()[:16] + ".npy")
        if f.exists():
            return np.load(f)
        model = {"me": "en_GB-alan-medium", "tv": "en_GB-cori-high"}[who]
        v = self.loaded.setdefault(who, None) or PiperVoice.load(str(LIVE / "voices" / f"{model}.onnx"))
        self.loaded[who] = v
        x = np.concatenate([c.audio_int16_array for c in v.synthesize(text, syn_config=SynthesisConfig(length_scale=1.0))])
        x = np.asarray(resample(x, v.config.sample_rate, 16000)).astype(np.float64)
        x = (x * 9000 / max(1, np.abs(x).max())).astype(np.int16)
        loud = np.flatnonzero(np.abs(x) > 250)
        x = x[max(0, loud[0] - 800): loud[-1] + 400]  # (so "stopped talking" is exactly the end of the clip)
        np.save(f, x)
        return x


class Voice:
    """Buddy's voice, as fast as the real one: 0.16 s to its first sound (the middle of 200 real turns, Dec 2026). What it
    says isn't scored by ear, so it is only a short tone."""
    available, error = True, ""

    async def stream(self, text):
        await asyncio.sleep(0.16)
        n = int(16000 * max(0.5, len(text) / 60))  # (no real voice says even "Yes." quicker than half a second)
        tone = (np.sin(np.arange(n) * 0.17) * 3000).astype(np.int16).tobytes()
        for i in range(0, len(tone), 6400):
            yield tone[i:i + 6400]


class Board:
    """Stands in for the desk unit: notes when each sound starts, and finishes playing at once."""

    def __init__(self):
        self.msgs, self.starts, self.session, self.bytes = [], [], None, 0

    async def send_text(self, t):
        await self.send_json(json.loads(t))

    async def send_json(self, m):
        self.msgs.append(m)
        if m.get("type") == "audio_start":
            self.starts.append((_mono(), m.get("text", "")))
        if m.get("type") == "audio_end" and self.session:
            asyncio.get_running_loop().call_later(0.02, lambda: asyncio.ensure_future(
                self.session.on_message({"type": "playback_done", "seq": m.get("seq")})))

    async def send_bytes(self, b):
        self.bytes += len(b)


class Result:
    def __init__(self, hub, text):
        self.hub, self.text, self.low = hub, text, text.lower().replace("’", "'")
        self.back = ""  # what it said by itself straight afterwards, to get back to something he wanted

    def clock(self, a) -> str:
        return a.time or datetime.fromtimestamp(a.at, UK).strftime("%H:%M")


class _Spotify:
    """Spotify's controls: writes down what was asked for."""
    connected = True

    def __init__(self, hub):
        self.hub = hub

    async def play(self, query="", kind="", **kw):
        self.hub.bench_played.append(query)
        return f"Playing {query} on Spotify."

    async def playlist_names(self):
        return "Your Spotify playlists are Jazz and Gym."

    def taste_line(self):
        return ""


def elsewhere(request: httpx.Request) -> httpx.Response:
    """The rest of the internet, made up and always the same."""
    url = str(request.url)
    if "open-meteo.com" in url and "geocoding" not in url:
        from tests.fakes import make_forecast
        return httpx.Response(200, json=make_forecast(START))
    if "geocoding" in url:
        return httpx.Response(200, json={"results": [{"name": "Richmond", "country": "United Kingdom", "latitude": 51.46,
                                                      "longitude": -0.3, "timezone": "Europe/London"}]})
    if "frankfurter" in url:
        return httpx.Response(200, json={"base": "USD", "date": "2026-12-15", "rates": {"GBP": 0.78, "EUR": 0.9}})
    return httpx.Response(404, json={})


async def converse(case, shared) -> list[dict]:
    from buddy.config import Settings
    from buddy.hub import Hub, Session
    current.set({"id": case.id, "began": _mono(), "ids": 0})
    folder = Path(tempfile.mkdtemp(prefix="buddy-bench-"))
    settings = Settings(folder)
    settings.update({"user_name": "Sam", "tts_engine": "piper", "piper_voice": str(LIVE / "voices/en_GB-alan-medium.onnx"),
                     "voice_learn_on": False, "sound_effects": False, "ai_news_on": False,
                     "alarm_sound_picked": True} | shared.settings)
    web = httpx.AsyncClient(transport=httpx.MockTransport(elsewhere))
    hub = Hub(settings, http=web, claude_http=httpx2.AsyncClient(transport=shared.tape, timeout=60), stt=shared.stt)
    hub.voiceid, hub.brain.rates_client, hub.bench_played = shared.voiceid, web, []
    hub.tts.piper = shared.piper
    hub.music.spotify = SimpleNamespace(signed_in=True, active=False, name="Kitchen Mac", control=_Spotify(hub))
    hub.greeted["Sam"] = _bench_time()
    if case.seed:
        case.seed(hub)
    board = Board()
    s = Session(hub, board, "device", "bench")
    board.session, s.info = s, {"fw": "1.8.15", "psram": True}
    hub.add(s)
    mic = asyncio.Queue()

    async def room():  # the microphone never stops: speech when there is some, a quiet room when there isn't
        nxt, left = _mono(), np.zeros(0, np.int16)
        while True:
            if not len(left) and not mic.empty():
                left = mic.get_nowait()
            frame, left = left[:FRAME], left[FRAME:]
            s.feed(np.pad(frame, (0, FRAME - len(frame))).astype(np.int16).tobytes())
            nxt += 0.02
            await asyncio.sleep(max(0, nxt - _mono()))
    pump = asyncio.create_task(room())
    rows = []
    try:
        await asyncio.sleep(0.3)
        for t in case.turns:
            rows.append(await turn(case, t, hub, s, board, mic, shared) | {"case": case.id, "area": case.area})
    finally:
        pump.cancel()
        s.drop_begun()
    return rows


def busy(hub, s) -> bool:
    return bool(s.turn_running or s.state in ("speaking", "thinking")
                or (s.endpointer and s.state == "listening" and s.endpointer.started) or (s.speak_task and not s.speak_task.done()))


async def turn(case, t, hub, s, board, mic, shared) -> dict:
    clip = shared.voices.say(t.by, t.say)
    if t.how == "later":  # 40 s go by: past the quiet listen, still near enough to carry on
        current.get()["skip"] = current.get().get("skip", 0.0) + 40
        s.soft_from -= 40 if getattr(s, "soft_from", 0) and s.soft_from < _bench_time() - 39 else 0
    if t.how == "wake":
        hub.set_awake(True)
        await s.start_listening(earcon=False)
        await asyncio.sleep(0.3)
    n_starts, n_log, before = len(board.starts), len(hub.conv.history), len(hub.log)
    alarms = [(a.id, a.at, a.time) for a in hub.alarms.list()]
    mic.put_nowait(clip)
    ended = _mono() + len(clip) / 16000
    deadline = ended + (5 if t.quiet else 14)
    await asyncio.sleep(len(clip) / 16000 + 0.3)
    calm = 0
    while _mono() < deadline and calm < (25 if len(board.starts) == n_starts else 14 if hub.brain.wanted.open and not t.quiet else 5):
        await asyncio.sleep(0.1)
        calm = 0 if busy(hub, s) else calm + 1
    if shared.trace:
        for e in list(hub.log)[before:]:
            print("   ", case.id, "|", {k: v for k, v in e.items() if k not in ("t", "session")})
        print("   ", case.id, "| end:", s.state, s.silent, "notes", list(s.turn_notes), "wakes", [(w.get("decision"), w.get("words"), w.get("why"), w.get("reason")) for w in hub.wakes.entries[-1:]] if hasattr(hub.wakes, "entries") else "")
    new = hub.conv.history[n_log:]
    said = " ".join(re.sub(r"\s*\(.*?on my own.*?\)", "", str(m["content"])) for m in new if m["role"] == "assistant").strip()
    turns = [e for e in list(hub.log)[before:] if e.get("event") == "turn"]
    if turns:
        said = " ".join(e.get("said") or "" for e in turns).strip()
    heard = turns[-1].get("heard", "") if turns else ""
    starts = [x for x in board.starts[n_starts:]]
    interim = [x for x in starts if turns and x[1] and x[1].strip() and x[1].strip()[:12] not in said]
    real = [x for x in starts if x not in interim]
    first = round(real[0][0] - ended, 2) if real else None
    if first is None and not t.quiet and turns and not said:
        first = 0.0  # done without a word
    r = Result(hub, said)
    r.back = " ".join(e.get("said") or "" for e in list(hub.log)[before:] if e.get("event") == "came_back")
    if t.quiet:
        changed = [(a.id, a.at, a.time) for a in hub.alarms.list()] != alarms
        wrong = [f"answered: {said[:60]!r}"] if starts or said else ["did something"] if changed else []
        return {"say": t.say, "heard": heard, "said": said, "s": None, "wrong": wrong, "style": [], "quiet": True,
                "points": 0 if wrong else 100, "interim": 0, "route": ""}
    wrong = [w for c in t.checks if (w := c(r))]
    if not turns:
        wrong = ["never answered"]
    if turns and turns[-1].get("intent") == "error":
        wrong.append("something broke")
    if current.get().get("missing"):
        wrong.append("not recorded yet: run with --live")
    style = manners(said, t)
    right = 1 - min(1, len(wrong) / max(1, len(t.checks) or 1)) if turns else 0
    fast = 0.0 if first is None else 1.0 if first <= BEST_S else 1 - 0.2 * (first - BEST_S) / (GOAL_S - BEST_S) if first <= GOAL_S \
        else max(0.0, 0.8 * (WORST_S - first) / (WORST_S - GOAL_S))
    manner = max(0.0, 1 - len(style) / 3) if turns else 0
    timing = next((e for e in reversed(list(hub.log)) if e.get("event") == "timing"), {})
    return {"say": t.say, "heard": heard, "said": said, "s": first, "wrong": wrong, "style": style, "quiet": False,
            "back": r.back, "points": round(50 * right + 30 * fast * (not wrong) + 20 * manner * (right > 0), 1), "interim": len(interim),
            "route": (turns[-1].get("intent") or "") + " " + (turns[-1].get("model") or "").replace("claude-", "") if turns else "",
            "parts": {k: timing.get(k) for k in ("wait", "ears", "haiku", "check", "search", "think", "voice", "hold")}}


def manners(said: str, t) -> list[str]:
    """How it was said: short, no fuss, no promises, nothing a person wouldn't say out loud."""
    low, out = said.lower().replace("’", "'"), []
    n = len(said.split())
    if n > t.words:
        out.append(f"{n} words, {t.words} is plenty")
    for bad, why in ((r"\b(?:would you like|want me to|shall i|let me know if|anything else|feel free)\b", "an offer on the end"),
                     (r"\bi'?(?:ll| will) (?:check|look (?:that|it) up|find out)\b|\bone sec\b|\bhang on\b|\blet me (?:check|look|see)\b", "a promise instead of an answer"),
                     (r"[*#_`]|\bhttps?:|\n\s*[-\d]", "not something you'd say aloud"),
                     (r"\bgreat question\b|\bas an ai\b|\bcertainly\b|\babsolutely\b|\bof course\b|\bunknown voice\b", "robot talk"),
                     (r"\bsorry\b", "an apology"), (r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{4}\b", "read out a code")):
        if re.search(bad, low):
            out.append(why)
    if low.count("sam") > 1:
        out.append("your name twice")
    return out


def median(x):
    x = sorted(x)
    return x[len(x) // 2] if x else None


def report(rows: list[dict], show: bool) -> dict:
    times = [r["s"] for r in rows if r["s"] is not None]
    areas: dict[str, list] = {}
    for r in rows:
        areas.setdefault(r["area"], []).append(r["points"])
    out = {"score": round(sum(r["points"] for r in rows) / max(1, len(rows)), 1), "turns": len(rows),
           "right": sum(not r["wrong"] for r in rows), "median_s": median(times), "p90_s": sorted(times)[int(.9 * len(times))] if times else None,
           "under_goal": round(100 * sum(x <= GOAL_S for x in times) / max(1, len(times))),
           "under_1s": round(100 * sum(x <= BEST_S for x in times) / max(1, len(times))),
           "areas": {a: round(sum(p) / len(p)) for a, p in areas.items()}}
    for r in sorted(rows, key=lambda r: r["points"]):
        if show or r["points"] < 75:
            t = "quiet" if r["quiet"] else f"{r['s']}s" if r["s"] is not None else "-"
            print(f"{r['points']:5} {t:6} {r['case']:13} {r['say'][:60]!r} -> {r['said'][:230]!r} [{r['route']}]"
                  + (f"\n        heard: {r['heard'][:90]!r}" if re.sub(r'\W', '', r['heard'].lower()) != re.sub(r'\W', '', r['say'].lower()) else "")
                  + (f"\n        then: {r['back']!r}" if r.get("back") else "")
                  + "".join(f"\n        WRONG {w}" for w in r["wrong"]) + "".join(f"\n        style: {w}" for w in r["style"])
                  + (f"\n        {r['parts']}" if r.get("parts") and (r["s"] or 0) > GOAL_S else ""))
    print(f"\nSCORE {out['score']} / 100   right {out['right']}/{out['turns']}   first word: median {out['median_s']}s, slowest tenth "
          f"{out['p90_s']}s   under 1.5s: {out['under_goal']}%   under 1s: {out['under_1s']}%\n" + "  ".join(f"{a} {p}" for a, p in out["areas"].items()))
    return out


async def main(a) -> dict:
    logging.disable(logging.CRITICAL if not a.debug else logging.NOTSET)
    import buddy.config
    if not (buddy.config.MODELS_DIR / "ears").exists():
        buddy.config.MODELS_DIR = LIVE.parent / "models"  # a work copy has no speech models: use the installed ones
    import buddy.hub  # noqa: F401
    from buddy import spend
    from buddy.config import Settings
    from buddy.stt import LocalSTT
    from buddy.voiceid import VoiceID
    from .cases import CASES
    if a.hard:
        from .hard import HARD as CASES  # noqa: N811
    import os
    os.environ["ANTHROPIC_API_KEY"] = (Settings(LIVE).secret("ANTHROPIC_API_KEY") or "none") if a.live else "none"
    os.environ["BUDDY_BENCH"] = "1"
    tmp = Path(tempfile.mkdtemp(prefix="buddy-bench-shared-"))
    base = Settings(tmp)
    voices = Voices(LIVE / "bench" / "voices")
    voiceid = VoiceID(tmp)
    for line in ("Hello there, this is me talking so that you can learn my voice properly.",
                 "I like walking by the river, and on Sundays I usually cook something slow for everyone.",
                 "The quick brown fox jumps over the lazy dog while the band plays on.",
                 "Could you tell me what the weather is going to be like at the weekend, please?",
                 *LEARN):
        voiceid.add_audio("Sam", voices.say("me", line))
    stt = LocalSTT(base)
    await asyncio.gather(asyncio.to_thread(stt.warm), asyncio.to_thread(voiceid.warm))
    only = set(filter(None, a.only.split(",")))
    chosen = [c for c in CASES if not only or c.id in only or c.area in only]
    for c in chosen:
        for t in c.turns:
            await asyncio.to_thread(voices.say, t.by, t.say)
    tape = Cassette(LIVE / "bench" / ("tapes-hard.json" if a.hard else "tapes.json"), a.live, lambda m, u: spend.cost_usd(m, u) + 0.01 * u.get("web_search_requests", 0))
    shared = SimpleNamespace(tape=tape, stt=stt, voices=voices, voiceid=voiceid, piper=Voice(), settings=json.loads(a.set), trace=a.trace)
    freeze()
    gate, began, took = asyncio.Semaphore(a.at_once), _mono(), {}

    async def one(c):
        async with gate:
            t0 = _mono()
            try:
                rows = await converse(c, shared)
                took[c.id] = round(_mono() - t0)
                return rows
            except Exception as e:  # noqa: BLE001
                if a.debug:
                    raise
                return [{"case": c.id, "area": c.area, "say": c.turns[0].say, "heard": "", "said": "", "s": None, "wrong": [f"crashed: {e!r}"],
                         "style": [], "quiet": False, "points": 0, "interim": 0, "route": ""}]
    # Longest first, so the last one doesn't run on its own.
    rows = [r for rs in await asyncio.gather(*(asyncio.create_task(one(c)) for c in sorted(chosen, key=lambda c: -len(c.turns)))) for r in rs]
    await tape.finish()
    out = report(rows, a.show)
    print(f"Claude: {tape.replayed} from recordings, {tape.live} live (${tape.spent:.3f}), {tape.stale} out of date, {tape.missing} missing. "
          f"Took {_mono() - began:.0f}s (longest: {sorted(took.items(), key=lambda x: -x[1])[:6]}).")
    out |= {"t": _real_time(), "stale": tape.stale, "missing": tape.missing, "note": a.save}
    (LIVE / "bench" / "last.json").write_text(json.dumps({"summary": out, "rows": rows}, indent=1))
    if a.save:
        with (LIVE / "bench" / "history.jsonl").open("a") as f:
            f.write(json.dumps(out) + "\n")
    return out


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--live", type=float, default=0.0, metavar="USD")
    p.add_argument("--only", default="")
    p.add_argument("--hard", action="store_true", help="the intelligence test (hard.py) instead of the usual one")
    p.add_argument("--set", default="{}", help='try settings: \'{"end_of_speech_ms": 400}\'')
    p.add_argument("--save", default="")
    p.add_argument("--at-once", type=int, default=4)
    p.add_argument("--show", action="store_true")
    p.add_argument("--trace", action="store_true", help="everything Buddy noted during each turn")
    p.add_argument("--debug", action="store_true")
    asyncio.run(main(p.parse_args()))
