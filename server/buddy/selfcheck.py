"""Plan S phase 5: the 3am self-check. While you sleep Buddy looks over itself, and only speaks up in the morning if
something is wrong.

  - the replay of your real lines (has anything changed in how I handle them since you last approved?)
  - Spotify is still connected, Claude / Groq / the voice are answering, the internet and disk space (health.py)
  - the desk unit is connected and its own warnings (memory, CPU, stalls) are clear
  - the mic is sending real sound (a mic that sends exact zeros, -270 dB, is a wiring problem)
Everything is read from what Buddy already knows, except the replay, which runs as a separate process so it can't hold
Buddy up. The result is data/selfcheck.json; /api/selfcheck shows it.
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .health import Finding

MIC_SILENT_AFTER_S = 300  # blocks arriving, but not one with any sound in it for this long


@dataclass
class Report:
    at: float = 0.0
    problems: list[str] = field(default_factory=list)
    checks: list[dict] = field(default_factory=list)
    told: bool = False

    def spoken(self) -> str:
        if not self.problems:
            return ""
        lead = "Morning. I checked myself overnight and " + ("there's one thing: " if len(self.problems) == 1 else "there are a few things: ")
        return lead + " ".join(p[:1].upper() + p[1:].rstrip(".") + "." for p in self.problems[:4])


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.report = Report()
        try:
            d = json.loads(self.path.read_text())
            self.report = Report(**{k: d[k] for k in ("at", "problems", "checks", "told") if k in d})
        except (OSError, json.JSONDecodeError, TypeError):
            pass

    def save(self, report: Report) -> None:
        self.report = report
        try:
            self.path.write_text(json.dumps(asdict(report), indent=1))
        except OSError:
            pass

    def pending(self) -> str:
        """What to say this morning, if there's anything and it hasn't been said."""
        r = self.report
        return r.spoken() if r.problems and not r.told and time.time() - r.at < 36 * 3600 else ""

    def add_problem(self, text: str) -> None:
        """Something noticed during the day that couldn't be said at the time (night, nobody about): said this morning."""
        r = self.report
        if text not in r.problems:
            r.problems.append(text)
        r.told, r.at = False, time.time()
        self.save(r)

    def mark_told(self) -> None:
        self.report.told = True
        self.save(self.report)


# ---------- the individual checks (plain values in, a Finding out: easy to test) ----------
def mic_finding(sessions: list, now: float | None = None) -> list[Finding]:
    """Desk units whose mic sends blocks but only zeros."""
    now = time.time() if now is None else now
    out = []
    for s in sessions:
        seen, live = getattr(s, "mic_seen_at", 0.0), getattr(s, "mic_live_at", 0.0)
        if seen and now - seen < 120 and now - live > MIC_SILENT_AFTER_S:
            mins = int((now - live) // 60)
            out.append(Finding("the mic", False, f"the {getattr(s, 'name', None) or 'desk unit'}'s mic has been sending "
                               f"nothing but silence for {mins} minutes: that's usually a loose wire"))
    return out


def board_findings(health: dict) -> list[Finding]:
    out = []
    for d in health.get("devices", []):
        for w in d.get("warnings", []):
            out.append(Finding("the desk unit", False, f"the desk unit reports: {str(w)[:120]}"))
    return out


def spotify_finding(wanted: bool, connected: bool) -> list[Finding]:
    return [Finding("Spotify", False, "Spotify has disconnected, so music won't play until it's linked again")] if wanted and not connected else []


def parse_replay(output: str, code: int) -> list[Finding]:
    m = re.search(r"(\d+) real lines, (\d+) handled differently, (\d+) crashed", output)
    if not m:
        return [Finding("my own handling of your lines", code == 0, "I couldn't replay your usual lines" if code else "")]
    lines, changed, crashed = (int(x) for x in m.groups())
    if crashed:
        return [Finding("my own handling of your lines", False, f"{crashed} of your usual lines now make me crash")]
    if changed:
        return [Finding("my own handling of your lines", False,
                        f"{changed} of your {lines} usual lines are handled differently from what you approved")]
    return [Finding("my own handling of your lines", True)]


async def replay(data_dir: Path, timeout_s: float = 900) -> list[Finding]:
    """Replay the real lines in a separate process (so it can't hold Buddy up), at low priority."""
    server_dir = Path(__file__).resolve().parents[1]
    env = {"BUDDY_DATA_DIR": str(data_dir), "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"}
    try:
        proc = await asyncio.create_subprocess_exec(
            "nice", "-n", "15", sys.executable, "-m", "buddy.replay", cwd=str(server_dir), env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except (asyncio.TimeoutError, OSError) as e:
        return [Finding("my own handling of your lines", False, f"the overnight replay didn't finish ({type(e).__name__})")]
    return parse_replay(out.decode(errors="replace"), proc.returncode or 0)


def build(findings: list[Finding], now: float | None = None) -> Report:
    return Report(at=time.time() if now is None else now, problems=[f.detail for f in findings if not f.ok],
                  checks=[{"name": f.name, "ok": f.ok, "detail": f.detail} for f in findings])
