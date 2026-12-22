"""Days and months the way people say them. The voice read "Dec" as "deck", and nobody says "Monday 14 December"
about next Monday: the day is enough."""
from __future__ import annotations

import re
from datetime import date

MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_MON = r"(?:Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)"
_DAY = r"(?:Mon|Tues?|Weds?|Thu(?:rs?)?|Fri|Sat|Sun)"
_NUM = r"\d{1,2}(?:st|nd|rd|th)?"
_MONTH = "(?:" + "|".join(MONTHS) + ")"


def _month(short: str) -> str:
    return next(m for m in MONTHS if m.startswith(short[:3]))


def _weekday(short: str) -> str:
    return next(d for d in DAYS if d.startswith(short[:3]))


def _soon(day: str, month: str, today: date) -> int | None:
    """How many days away that date is, if it's within the week ahead."""
    for year in (today.year, today.year + 1):
        try:
            away = (date(year, MONTHS.index(month) + 1, int(re.sub(r"\D", "", day))) - today).days
        except ValueError:
            return None
        if 0 <= away <= 7:
            return away
    return None


def asks_the_date(text: str) -> bool:
    """"What's the date?", "what date is Friday?": then "Tuesday the 15th of December" is the answer, not clutter."""
    return bool(re.search(r"\bdate\b|\bwhat day of the month\b|\bthe how many\w*\b", text or "", re.I))


def spoken_dates(text: str, today: date | None = None) -> str:
    today = today or date.today()
    t = text or ""
    t = re.sub(rf"\b({_NUM}) ({_MON})\b(?:\.(?= [a-z0-9]))?", lambda m: f"{m[1]} {_month(m[2])}", t)
    t = re.sub(rf"\b({_MON})\b\.? ({_NUM})\b", lambda m: f"{_month(m[1])} {m[2]}", t)
    t = re.sub(rf"\b({_DAY})\b\.?(?=,? (?:the )?{_NUM}\b)", lambda m: _weekday(m[1]), t)
    t = re.sub(rf"\b(due|on|by|until|this|next) ({_DAY})\b(?!')", lambda m: f"{m[1]} {_weekday(m[2])}", t)

    def day_only(m):  # "Monday 14 December" -> "Monday", when that's this coming week
        away = _soon(m["num"], m["month"] or m["month2"], today)
        right = away is not None and DAYS[date.fromordinal(today.toordinal() + away).weekday()] == m["day"]
        return m["day"] if right else m[0]
    t = re.sub(rf"\b(?P<day>{'|'.join(DAYS)}),? (?:(?:the )?(?P<num>{_NUM})(?: of)? (?P<month>{_MONTH})"
               rf"|(?P<month2>{_MONTH}) (?:the )?(?P<num2>{_NUM}))(?: 20\d\d)?\b",
               lambda m: day_only({0: m[0], "day": m["day"], "num": m["num"] or m["num2"], "month": m["month"],
                                   "month2": m["month2"]}), t)

    def bare(m):  # "due 14 December" -> "due Monday"
        away = _soon(m[2], m[3], today)
        if away is None:
            return m[0]
        if away <= 1:
            word = "today" if away == 0 else "tomorrow"
            return word if m[1].lower() == "on" else f"{m[1]} {word}"
        return f"{m[1]} {DAYS[date.fromordinal(today.toordinal() + away).weekday()]}"
    return re.sub(rf"\b([Dd]ue|[Oo]n|[Bb]y) (?:the )?({_NUM})(?: of)? ({_MONTH})\b(?: 20\d\d)?", bare, t)


class NoNotes:
    """Claude sometimes writes a private note into its answer. An answer is spoken as it's written, so the note has
    to be caught on the way through (Dec 2026: one was read out, and Buddy then heard itself say "going quiet")."""
    OPEN = (("[[", "]]"), ("(Background note", ")"))

    def __init__(self):
        self.held, self.until, self.gap = "", "", False  # gap: skip the space a note leaves behind

    def feed(self, delta: str) -> str:
        self.held += delta
        out = ""
        while self.held:
            if self.until:
                end = self.held.find(self.until)
                if end < 0:
                    self.held = self.held[-(len(self.until) - 1):] if len(self.until) > 1 else ""
                    break
                self.held, self.until, self.gap = self.held[end + len(self.until):], "", True
                continue
            if self.gap:
                self.held = self.held.lstrip()
                self.gap = not self.held
                continue
            found = [(self.held.find(a), a, b) for a, b in self.OPEN if a in self.held]
            if found:
                i, a, b = min(found)
                out, self.held, self.until = out + self.held[:i], self.held[i + len(a):], b
                continue
            # keep back a tail that could be the start of a note
            keep = max((n for a, _ in self.OPEN for n in range(1, len(a)) if self.held.endswith(a[:n])), default=0)
            out, self.held = out + self.held[:len(self.held) - keep], self.held[len(self.held) - keep:]
            break
        return out

    def rest(self) -> str:
        left, self.held = ("" if self.until else self.held), ""
        return left
