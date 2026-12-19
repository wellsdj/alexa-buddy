"""The price, before anything is spent (Plan B, Buddy 2). Wells's rule: for ANY coding task Buddy says what it thinks
it will cost and waits for a yes. It never just starts.

Everything here is plain code: no model is called. Steps:
  1. triage: firmware (never by voice), a setting (free), or a small / medium / feature-sized code change;
  2. likely files: words from the request searched for in the project's file names and text;
  3. tokens: the files read (characters / 4), the steps a job of that size takes, the writing, the tests' output,
     with the prompt cache counted the way Anthropic charges it (spend.py's prices);
  4. +50%: the price said out loud is the expected cost, and the job stops and asks at 1.5 times it.
Each finished job writes "estimated vs actual" to data/code/estimates.jsonl; the last ten nudge later guesses.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import spend
from .jobboard import SENSITIVE
from .projects import SKIP_DIRS, SOURCE_EXT

FIRMWARE = re.compile(r"\b(firmware|esp32|the board|desk unit'?s? (code|program|lights?)|flash(ing)? (it|the board)|"
                      r"led ring|light ring|pcm5102|i2s|psram|partition)\b", re.I)
SETTING = re.compile(r"^(?:(?:can you|could you|please)\s+)?(?:make (?:your|the) (?:voice|wake(?: word)?|volume)|"
                     r"(?:turn|set) (?:the )?(?:volume|wake (?:word )?sensitivity|voice speed)|speak (?:slower|faster|louder|"
                     r"quieter)|talk (?:slower|faster|louder|quieter)|be (?:louder|quieter))\b", re.I)
SMALL = re.compile(r"\b(typo|spelling|rename|reword|wording|word(?:ing)? of|say .{1,40} instead of|change the (?:text|"
                   r"message|phrase|line|word|colou?r|name|number|default)|tweak|small change|one line|fix the (?:typo|"
                   r"wording|text))\b", re.I)
FEATURE = re.compile(r"\b(new (?:feature|skill|ability|page|mode|command|tool)|add (?:a|an|the ability|support)|be able to|"
                     r"make (?:it|you|buddy) (?:able|learn|remember|understand)|build|create|integrat|connect to|"
                     r"whole|from scratch|redesign|rewrite)\b", re.I)
STOP = set("""a an the and or but to of in on for with at by from is are was were be been it its this that these those i
you me my your we our us he she they them his her their please can could would will should just make made do does did
have has had so if then than also very really some any more less into onto about like want need get got buddy hey able
when what which who how why where there here not no yes add change fix use using new code file files thing things""".split())

PRICE_MODELS = {"haiku": "claude-haiku", "sonnet": "claude-sonnet"}
SIZES = {   # how a job of each size usually goes: files read, steps (model calls), words written per step
    "small": {"files": 2, "turns": 7, "out": 350, "test_out": 2500},
    "medium": {"files": 4, "turns": 13, "out": 450, "test_out": 4000},
    "feature": {"files": 6, "turns": 22, "out": 600, "test_out": 5000},
}
BASE_TOKENS = 4200          # the coder's instructions, the project's rules and the tool definitions
FILE_READ_CAP = 24_000      # characters of one file read in one go
MARGIN = 1.5                # the job stops and asks at this times the estimate
PLAN_TOKENS_IN, PLAN_TOKENS_OUT = 5200, 700   # the cheap planner: excerpts only, a short plan back


@dataclass
class Estimate:
    kind: str                       # firmware | setting | small | medium | feature
    model: str = "haiku"            # haiku | sonnet
    files: list[str] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    usd: float = 0.0                # the expected cost of building
    usd_max: float = 0.0            # where it stops and asks (MARGIN times the expected cost)
    plan_usd: float = 0.0           # the cheap plan first
    calibration: float = 1.0

    def say(self) -> str:
        """"about 4 pence, 6 pence at most, on Haiku"."""
        model = "Haiku" if self.model == "haiku" else "Sonnet 5.5"
        most = spend.say_money(self.usd_max).replace("about ", "")
        return f"{spend.say_money(self.usd)}, {most} at most, on {model}"

    def as_dict(self) -> dict:
        return asdict(self)


def triage(task: str) -> str:
    t = (task or "").strip()
    if FIRMWARE.search(t):
        return "firmware"
    if SETTING.search(t):
        return "setting"
    if SMALL.search(t) and not FEATURE.search(t):
        return "small"
    if FEATURE.search(t):
        return "feature"
    return "medium"


def keywords(task: str) -> list[str]:
    words = re.findall(r"[a-z][a-z0-9_]{2,}", (task or "").lower())
    out: list[str] = []
    for w in words:
        if w in STOP or w in out:
            continue
        out.append(w)
        if w.endswith("s") and len(w) > 4 and w[:-1] not in out:
            out.append(w[:-1])          # "timers" finds timer.py
    return out[:12]


def _source_files(root: Path, limit: int = 3000) -> list[Path]:
    out: list[Path] = []
    stack = [root]
    while stack and len(out) < limit:
        d = stack.pop()
        try:
            entries = sorted(d.iterdir())
        except OSError:
            continue
        for p in entries:
            if p.is_dir():
                if p.name not in SKIP_DIRS and not p.name.startswith("."):
                    stack.append(p)
            elif p.suffix.lower() in SOURCE_EXT and not SENSITIVE.search(p.name):
                out.append(p)
    return out


def likely_files(root: Path, task: str, n: int = 6) -> list[tuple[str, int]]:
    """[(relative path, size in characters)], the files a request most likely touches, best first. No model."""
    root = Path(root).resolve()
    keys = keywords(task)
    scored: list[tuple[float, str, int]] = []
    for f in _source_files(root):
        try:
            size = f.stat().st_size
        except OSError:
            continue
        if size > 400_000:
            continue
        rel = str(f.relative_to(root))
        name = rel.lower()
        score = sum(12.0 for k in keys if k in Path(name).name)
        if keys and size < 200_000:
            try:
                text = f.read_text(errors="replace").lower()
            except OSError:
                text = ""
            score += sum(min(text.count(k), 8) for k in keys)
        if "/tests/" in "/" + name or name.startswith("test"):
            score *= 0.5                # tests come along, but the code comes first
        if score > 0:
            scored.append((score, rel, size))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [(rel, size) for _, rel, size in scored[:n]]


def calibration(data_dir) -> float:
    """How far off the last ten guesses were (actual / estimated), kept between half and three times."""
    path = Path(data_dir) / "code" / "estimates.jsonl"
    try:
        rows = [json.loads(x) for x in path.read_text().splitlines() if x.strip()][-10:]
    except (OSError, ValueError):
        return 1.0
    ratios = sorted(r["actual_usd"] / r["est_usd"] for r in rows if r.get("est_usd", 0) > 0 and "actual_usd" in r)
    if len(ratios) < 3:
        return 1.0
    mid = ratios[len(ratios) // 2]
    return max(0.5, min(3.0, mid))


def remember(data_dir, est: dict, actual_usd: float, task: str = "") -> None:
    path = Path(data_dir) / "code" / "estimates.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps({"kind": est.get("kind"), "model": est.get("model"), "est_usd": round(est.get("usd", 0), 5),
                            "actual_usd": round(actual_usd, 5), "words": len(task.split())}) + "\n")


def tokens_for(kind: str, file_chars: list[int]) -> tuple[float, float, int, int]:
    """Simulate a job's model calls with the prompt cache: (fresh-equivalent input tokens, output tokens, raw in, raw out).
    Each call reads everything before it from the cache (a tenth of the price) and writes what's new (1.25 times)."""
    size = SIZES[kind]
    reads = [min(c, FILE_READ_CAP) / 4 for c in file_chars[:size["files"]]] or [1500.0]
    turns = size["turns"]
    context = float(BASE_TOKENS)
    billed_in = raw_in = 0.0
    out_total = 0
    for i in range(turns):
        new = 120.0                                  # the tool's short answer or the last step
        if i < len(reads):
            new += reads[i]                          # a file read
        if i in (turns - 3, turns - 1):
            new += size["test_out"] / 4              # test output
        if i == 0:
            billed_in += context * spend.CACHE_WRITE
        else:
            billed_in += context * spend.CACHE_READ + new * spend.CACHE_WRITE
        raw_in += context + new
        context += new + size["out"]
        out_total += size["out"]
    return billed_in, float(out_total), int(raw_in), out_total


def estimate(task: str, root: Path | None, *, model: str | None = None, kind: str | None = None,
             files: list[tuple[str, int]] | None = None, data_dir=None) -> Estimate:
    kind = kind or triage(task)
    est = Estimate(kind=kind)
    if kind in ("firmware", "setting"):
        return est
    if files is None:
        files = likely_files(root, task, SIZES[kind]["files"] + 2) if root else []
    est.files = [f for f, _ in files]
    est.model = model or ("sonnet" if kind == "feature" else "haiku")
    pin, pout = spend.price_of(PRICE_MODELS[est.model])
    billed_in, out, raw_in, raw_out = tokens_for(kind, [c for _, c in files])
    est.tokens_in, est.tokens_out = raw_in, raw_out
    est.calibration = calibration(data_dir) if data_dir else 1.0
    est.usd = (billed_in * pin + out * pout) / 1_000_000 * est.calibration
    est.usd_max = est.usd * MARGIN
    hp_in, hp_out = spend.price_of("claude-haiku")
    est.plan_usd = (PLAN_TOKENS_IN * hp_in + PLAN_TOKENS_OUT * hp_out) / 1_000_000
    return est
