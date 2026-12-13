"""The check-up file: one page you, Buddy and Claude can all read ("Buddy check-up.md" in your home folder).

Your notes go under "From you" (say "add to the check-up: ..." or type them in). Once a day Buddy adds what it
counted and what it thinks needs work. No model is asked: it's plain counting, so it costs nothing."""
from __future__ import annotations

import json
import statistics
from datetime import datetime
from pathlib import Path

DAILY_AT_HOUR = 21
KEEP_DAYS = 30
COUNTED = {"turn", "nothing_heard", "no_speech", "wake_rejected", "heard", "false_cut_in", "error", "stuck",
           "alarm_missed", "reminder_missed"}
INTRO = """# Buddy check-up

Write anything you want fixed under **From you** (or say "hey buddy, add to the check-up: ...").
Buddy adds a check every evening. Ask Claude to "work through the check-up" and it starts from this page.
"""
NOTES, CHECKS = "## From you", "## Daily checks"


class Checkup:
    def __init__(self, settings):
        self.settings = settings
        self.counts_path = Path(settings.data_dir) / "checkup_counts.json"
        try:
            self.counts = json.loads(self.counts_path.read_text())
        except (OSError, ValueError):
            self.counts = {}
        self._dirty = False

    @property
    def path(self) -> Path:
        return Path(self.settings["checkup_file"] or Path.home() / "Buddy check-up.md").expanduser()

    # ---------- counting ----------
    def count(self, event: str, data: dict, now: datetime | None = None) -> None:
        if event == "board_limits":
            keys = [f"board: {w.get('what')}" for w in data.get("warnings", [])]
        elif event in COUNTED:
            keys = [event]
        else:
            return
        day = self.counts.setdefault((now or datetime.now()).date().isoformat(), {})
        for k in keys:
            day[k] = day.get(k, 0) + 1
        self._dirty = True

    def save_counts(self) -> None:
        if not self._dirty:
            return
        self.counts = dict(sorted(self.counts.items())[-KEEP_DAYS:])
        try:
            self.counts_path.write_text(json.dumps(self.counts))
            self._dirty = False
        except OSError:
            pass

    # ---------- the page ----------
    def _read(self) -> tuple[str, str]:
        """(everything above the daily checks, the daily checks)."""
        try:
            text = self.path.read_text()
        except OSError:
            text = INTRO + f"\n{NOTES}\n"
        if NOTES not in text:
            text = text.rstrip() + f"\n\n{NOTES}\n"
        top, _, checks = text.partition(CHECKS)
        return top.rstrip() + "\n", checks.strip()

    def _write(self, top: str, checks: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(f"{top}\n{CHECKS}\n\n{checks}\n")

    def add_note(self, note: str, now: datetime | None = None) -> None:
        top, checks = self._read()
        when = (now or datetime.now()).strftime("%-d %b")
        self._write(top + f"- [ ] {note.strip().rstrip('.')} ({when})\n", checks)

    def notes(self) -> list[str]:
        top, _ = self._read()
        return [line[6:].strip() for line in top.splitlines() if line.startswith("- [ ] ")]

    def speed_ms(self, now: datetime) -> int | None:
        waits = []
        try:
            for line in (Path(self.settings.data_dir) / "timings.jsonl").read_text().splitlines()[-500:]:
                row = json.loads(line)
                if datetime.fromtimestamp(row["t"]).date() == now.date() and row.get("total"):
                    waits.append(row["total"])
        except (OSError, ValueError, KeyError):
            pass
        return int(statistics.median(waits)) if waits else None

    def look(self, now: datetime) -> tuple[list[str], list[str]]:
        """(what happened today, what needs work)."""
        c = self.counts.get(now.date().isoformat(), {})
        turns = c.get("turn", 0)
        unheard = c.get("nothing_heard", 0) + c.get("no_speech", 0)
        speed = self.speed_ms(now)
        seen = [f"**Talking:** answered {turns} times.",
                f"**Hearing:** {unheard} times it couldn't make out words; stopped for nothing "
                f"{c.get('false_cut_in', 0)} times.",
                f"**Butting in:** stayed quiet {c.get('wake_rejected', 0)} times it half-heard its name."]
        if speed:
            seen.append(f"**Speed:** half of answers started within {speed / 1000:.1f} s.")
        work = []
        if unheard > max(10, turns // 3):
            work.append("Hearing: it often couldn't make out the words.")
        if c.get("false_cut_in", 0) > 3:
            work.append("Cutting itself off: it stopped for nothing several times.")
        if speed and speed > 3000:
            work.append("Speed: answers were slow to start.")
        for key, label in (("stuck", "It got stuck thinking"), ("error", "Something went wrong inside"),
                           ("alarm_missed", "An alarm was missed"), ("reminder_missed", "A reminder was missed")):
            if c.get(key):
                work.append(f"{label} ({c[key]}).")
        work += [f"Desk unit: {k[7:]} ({n})." for k, n in c.items() if k.startswith("board: ")]
        return seen, work

    def write_today(self, now: datetime | None = None) -> list[str]:
        now = now or datetime.now()
        seen, work = self.look(now)
        head = f"### {now.strftime('%A %-d %B %Y')}"
        entry = "\n".join([head, *[f"- {s}" for s in seen], "- **Needs work:**" + ("" if work else " nothing stood out."),
                           *[f"  - {w}" for w in work]])
        top, checks = self._read()
        days = [d for d in ("\n" + checks).split("\n### ") if d.strip()]
        days = [f"### {d.strip()}" for d in days if f"### {d.strip()}".split("\n")[0] != head]
        self._write(top, "\n\n".join([entry, *days][:KEEP_DAYS]))
        return work

    def done_today(self, now: datetime) -> bool:
        return f"### {now.strftime('%A %-d %B %Y')}" in self._read()[1]

    def tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now()
        self.save_counts()
        if now.hour >= DAILY_AT_HOUR and not self.done_today(now):
            self.write_today(now)
