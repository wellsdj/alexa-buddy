"""Tennis at Pensford (ClubSpark), done the same way every time, in code.

Claude used to work the site out step by step, and got it wrong: it read the page before the court grid had
loaded ("no courts free"), got stuck on ClubSpark's extra "Login" button, or tried the wrong email. Now Buddy:

1. opens the booking sheet for the day in its home browser;
2. if it lands on the sign-in page, presses "Login" (LTA) and fills in the saved tennis login itself;
3. waits until the court grid is really there, and reads every free slot straight from the page;
4. answers from that (no Claude at all for "are there any courts?"), favourite courts first;
5. to book, opens the best slot and hands the last form to the online helper, which asks "shall I book it?"
   before confirming anything.

If the page ever looks different (ClubSpark changes it), it says so and the step-by-step helper takes over.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import date as Date, datetime

log = logging.getLogger("buddy.tennis")

CLUB = "https://clubspark.lta.org.uk/PensfordTennisClub"
CLUB_NAME = "Pensford"
SITE = "https://clubspark.lta.org.uk/"
GRID_WAIT_S = 15.0  # the grid fills itself in after the page loads: wait up to this long for it
SIGN_IN_STEP_S = 15.0  # each sign-in page, at most


def sheet_url(day: str) -> str:
    return f"{CLUB}/Booking/BookByDate#?date={day}"


USER_BOX = ('input[type="email"], input[autocomplete="username"], input[name*="user" i], input[id*="user" i], '
            'input[name*="email" i], input[id*="email" i], input[name*="login" i], input[placeholder*="user" i], '
            'input[placeholder*="email" i], input[aria-label*="user" i], input[aria-label*="email" i]')
SUBMIT_BUTTON = ('button:text-is("Log in"), button:text-is("Login"), button:text-is("Sign in"), button:text-is("Continue"), '
                 'button:text-is("Next"), button[type="submit"], input[type="submit"]')


def on_sign_in(url: str) -> bool:
    u = (url or "").lower()
    return "clubspark.lta.org.uk" not in u.split("?")[0] or "/account/signin" in u


# Reads the booking sheet. Each free slot is a link ("Book at 14:00 - 15:00", class "not-booked") inside a court's
# column. Marks each with data-tennis-n so it can be clicked later. Written to cope with small layout changes.
READ_GRID_JS = r"""
() => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const courtOf = el => {
    const named = el.closest('[data-resource-name]');
    if (named) return clean(named.getAttribute('data-resource-name'));
    for (const a of [el.getAttribute('aria-label'), el.title, el.innerText]) {
      const m = /court\s*\d+[a-z]?/i.exec(a || '');
      if (m) return clean(m[0]);
    }
    const col = el.closest('.resource, [class*="resource-column"], [data-resource-id]');
    if (col) {
      const h = col.querySelector('.resource-header, .resource-name, h2, h3, h4, header');
      if (h) return clean(h.innerText);
    }
    return '';
  };
  const hhmm = m => String(Math.floor(m / 60)).padStart(2, '0') + ':' + String(m % 60).padStart(2, '0');
  document.querySelectorAll('[data-tennis-n]').forEach(e => e.removeAttribute('data-tennis-n'));
  const slots = [];
  let n = 0;
  const seen = new Set();
  for (const el of document.querySelectorAll('a.book-interval, .not-booked, [data-test-id^="booking-"], a, button')) {
    if (seen.has(el)) continue;
    const cls = String(el.className || '');
    const text = clean(el.innerText);
    const free = /not-booked/.test(cls) || /^book at\b/i.test(text);
    if (!free) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 1 && r.height < 1 && !/not-booked/.test(cls)) continue;
    seen.add(el);
    let start = '', end = '';
    const t = /(\d{1,2}:\d{2})\s*[-–to]+\s*(\d{1,2}:\d{2})/i.exec(text + ' ' + (el.getAttribute('aria-label') || ''));
    if (t) { start = t[1]; end = t[2]; }
    else {
      const id = el.getAttribute('data-test-id') || '';
      const m = /\|(\d+)$/.exec(id);
      if (m) { start = hhmm(+m[1]); end = hhmm(+m[1] + 60); }
    }
    if (!start) continue;
    n += 1;
    el.setAttribute('data-tennis-n', String(n));
    const price = /£\s?\d+(?:\.\d{2})?/.exec(clean((el.closest('.resource-interval') || el).innerText));
    slots.push({n, court: courtOf(el), start, end, price: price ? price[0] : ''});
  }
  const courts = new Set([...document.querySelectorAll('[data-resource-name]')].map(e => e.getAttribute('data-resource-name')));
  const booked = document.querySelectorAll('.booking, .unavailable, [class*="booked"]:not(.not-booked)').length;
  const text = clean(document.body ? document.body.innerText : '');
  return {slots, courts: [...courts], booked, signin: /sign in to book/i.test(text),
          closed: /no (sessions|bookings|courts) available|closed/i.test(text) && !slots.length,
          text: text.slice(0, 600)};
}
"""

# Cookie banners: always the least-sharing choice.
COOKIES_NO = re.compile(r"^(reject all|reject|decline|necessary only|only necessary|use necessary cookies only)$", re.I)


def to_min(t: str) -> int:
    h, m = t.split(":")
    return int(h) * 60 + int(m)


def say_time(t: str) -> str:
    """'14:00' -> '2', '15:30' -> 'half 3', '09:15' -> '9:15' (spoken, British)."""
    h, m = (int(x) for x in t.split(":"))
    h12 = h % 12 or 12
    if m == 0:
        return f"{h12}"
    if m == 30:
        return f"half {h12}"
    return f"{h12}:{m:02d}"


def say_span(a: str, b: str) -> str:
    return f"{say_time(a)} till {say_time(b)}"


def court_no(name: str) -> int | None:
    m = re.search(r"(\d+)", name or "")
    return int(m.group(1)) if m else None


def favourites(setting: str) -> list[int]:
    return [int(x) for x in re.findall(r"\d+", setting or "")]


@dataclass
class Want:
    day: str  # YYYY-MM-DD
    start: str = ""  # HH:MM, or "" for "any time"
    end: str = ""
    book: bool = False
    court: int | None = None  # they asked for a particular one


@dataclass
class Court:
    name: str
    free: list[tuple[int, int]] = field(default_factory=list)  # merged free spans, minutes from midnight
    slots: list[dict] = field(default_factory=list)

    @property
    def number(self) -> int | None:
        return court_no(self.name)

    def covers(self, start: int, end: int) -> bool:
        return any(a <= start and end <= b for a, b in self.free)


def group(slots: list[dict]) -> dict[str, Court]:
    courts: dict[str, Court] = {}
    for s in slots:
        name = s.get("court") or "a court"
        c = courts.setdefault(name, Court(name))
        c.slots.append(s)
    for c in courts.values():
        spans = sorted((to_min(s["start"]), to_min(s["end"])) for s in c.slots if s.get("start") and s.get("end"))
        merged: list[tuple[int, int]] = []
        for a, b in spans:
            if merged and a <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], b))
            else:
                merged.append((a, b))
        c.free = merged
    return courts


def ranked(courts: dict[str, Court], favs: list[int], asked: int | None = None) -> list[Court]:
    """The court they asked for, then their favourites in their order, then the rest by number."""
    def key(c: Court):
        n = c.number
        if asked is not None and n == asked:
            return (0, 0, 0)
        if n in favs:
            return (1, favs.index(n), 0)
        return (2, n if n is not None else 99, 0)
    return sorted(courts.values(), key=key)


def day_words(day: str, today: Date) -> str:
    d = Date.fromisoformat(day)
    gap = (d - today).days
    if gap == 0:
        return "today"
    if gap == 1:
        return "tomorrow"
    return d.strftime("%A") if 0 < gap < 7 else d.strftime("%A %-d %B")


def hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def courts_words(names: list[str]) -> str:
    """["Court 6", "Court 1", "Court 3"] -> "courts 6, 1 and 3" (short, so it's easy to take in by ear)."""
    nums = [str(court_no(n)) if court_no(n) is not None else n for n in names]
    if len(nums) == 1:
        return f"court {nums[0]}"
    return "courts " + ", ".join(nums[:-1]) + " and " + nums[-1]


PARTS = [("in the morning", 0, 12 * 60), ("in the afternoon", 12 * 60, 17 * 60), ("in the evening", 17 * 60, 24 * 60)]


def summarise(courts: dict[str, Court], want: Want, favs: list[int], today: Date) -> tuple[str, Court | None]:
    """What to say, and the best court for what they want (None if nothing fits). Kept short and general: it's
    heard, not read, so a list of every court and every time is too much to take in."""
    when = day_words(want.day, today)
    if not courts:
        return f"There are no courts free at {CLUB_NAME} {when}.", None
    order = ranked(courts, favs, want.court)
    if want.start:
        s = to_min(want.start)
        e = to_min(want.end) if want.end else s + 60
        fits = [c for c in order if c.covers(s, e)]
        span = say_span(hhmm(s), hhmm(e))
        if fits:
            best = fits[0]
            others = [c.name for c in fits[1:3]]
            more = f", and so {'is' if len(others) == 1 else 'are'} {courts_words(others)}" if others else ""
            return f"{best.name} is free {when} from {span}{more}.", best
        # Nothing for the whole time: the nearest free time, roughly.
        near = []
        for c in order:
            for a, b in c.free:
                if b - a >= min(60, e - s) and abs(a - s) <= 180:
                    near.append((abs(a - s), c, a, b))
        near.sort(key=lambda x: x[0])
        if not near:
            return f"Nothing's free at {CLUB_NAME} {when} around {say_time(hhmm(s))}.", None
        _, c, a, b = near[0]
        return f"Nothing's free for {span} {when}, but {c.name} is free from about {say_span(hhmm(a), hhmm(b))}.", None
    # Any time: which courts are free in each part of the day (at least half an hour), not every slot.
    bits = []
    for part, lo, hi in PARTS:
        names = [c.name for c in order if any(min(b, hi) - max(a, lo) >= 30 for a, b in c.free)]
        if names:
            bits.append(f"{part}, {courts_words(names[:3])}")
    if not bits:
        return f"There's hardly anything free at {CLUB_NAME} {when}.", order[0]
    return (f"{when[0].upper() + when[1:]} at {CLUB_NAME} there's free: " + "; ".join(bits)
            + ". What time are you thinking of playing?"), order[0]


class ClubSpark:
    """Drives one Browser (online.Browser) through ClubSpark."""

    def __init__(self, browser, logins, settings):
        self.b = browser
        self.logins = logins
        self.settings = settings

    def login(self) -> dict | None:
        """The saved tennis login: the one for ClubSpark/LTA, or an account called "lta", "tennis" or "clubspark"."""
        if not self.logins:
            return None
        found = self.logins.find(SITE)
        if found and found[1].get("password"):
            return found[1]
        return None

    async def _visible(self, selector: str):
        loc = self.b.page.locator(selector)
        for i in range(min(await loc.count(), 8)):
            el = loc.nth(i)
            try:
                if await el.is_visible():
                    return el
            except Exception:  # noqa: BLE001
                continue
        return None

    async def _no_cookies(self) -> None:
        try:
            for el in await self.b.page.get_by_role("button").all():
                name = ((await el.inner_text(timeout=500)) or "").strip()
                if COOKIES_NO.match(name) and await el.is_visible():
                    await el.click(timeout=2000)
                    return
        except Exception:  # noqa: BLE001 - no banner, or it went
            pass

    async def _wait_moved(self, before: str, timeout: float = SIGN_IN_STEP_S) -> None:
        end = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < end:
            await asyncio.sleep(0.4)
            if self.b.page.url != before:
                break
        await self.b._settle()
        await asyncio.sleep(0.6)

    async def sign_in(self) -> str | None:
        """On ClubSpark's sign-in page: press Login (LTA) and fill in the saved login. None if signed in,
        otherwise what went wrong, in words to say."""
        page = self.b.page
        if not on_sign_in(page.url):
            return None
        login = self.login()
        if not login:
            return ("I need your tennis login. Add it on Buddy's page under Settings, Website logins: name it "
                    "\"tennis\", with your LTA email or username and password.")
        await self._no_cookies()
        lta = await self._visible('button[name="idp"][value^="LTA"], button:has-text("Login")')
        if lta is not None:
            before = page.url
            await lta.click(timeout=8000)
            await self._wait_moved(before)
        for step in range(4):
            log.info("tennis sign-in step %d: %s", step + 1, page.url.split("?")[0])
            if not on_sign_in(page.url):
                return None
            await self._no_cookies()
            pw = await self._visible('input[type="password"]')
            # The real LTA page (mylta.my.site.com, Dec 2026) labels its username box only by placeholder: no name,
            # no id, type="text". So placeholders and labels count too, then any plain text box as a last resort.
            user = await self._visible(USER_BOX) or await self._visible('input[type="text"], input:not([type])')
            before = page.url
            if user is not None and not (await user.input_value()):
                await user.fill(login.get("username", ""))
            if pw is not None:
                await pw.fill(login.get("password", ""))
            if pw is None and user is None:
                break
            # Its "Log in" is a type="button" run by script: Enter does nothing there, so click the button.
            button = await self._visible(SUBMIT_BUTTON)
            if button is not None:
                await button.click(timeout=8000)
            else:
                await (pw or user).press("Enter")  # a two-step sign-in may only have the username on this page
            await self._wait_moved(before)
            if on_sign_in(page.url):
                body = await page.inner_text("body")
                if re.search(r"incorrect|invalid|wrong|not recogni[sz]ed|doesn'?t match|try again", body, re.I) \
                        and await self._visible('input[type="password"]') is not None:
                    return "the LTA sign-in didn't accept your saved password. Check it on Buddy's Settings page."
        return None if not on_sign_in(page.url) else "I couldn't get past the ClubSpark sign-in page."

    async def open_day(self, day: str) -> dict:
        """The booking sheet for a day, signed in, with the grid read. Raises RuntimeError with words to say."""
        await self.b.open(sheet_url(day))
        if on_sign_in(self.b.page.url):
            problem = await self.sign_in()
            if problem:
                raise RuntimeError(problem)
            await self.b.open(sheet_url(day))  # sign-in comes back without the date
        await self._no_cookies()
        return await self.read_grid()

    async def read_grid(self) -> dict:
        """Wait until the grid has drawn (up to GRID_WAIT_S), then read it."""
        end = asyncio.get_running_loop().time() + GRID_WAIT_S
        grid: dict = {}
        last = -1
        while True:
            grid = await self.b.page.evaluate(READ_GRID_JS)
            ready = grid["slots"] or grid["courts"] or grid["booked"] or grid["closed"]
            if grid.get("signin"):
                raise RuntimeError("ClubSpark signed me out half way.")
            if ready and len(grid["slots"]) == last:
                break  # drawn, and stopped changing
            last = len(grid["slots"]) if ready else -1
            if asyncio.get_running_loop().time() > end:
                break
            await asyncio.sleep(0.7)
        grid["seen"] = bool(grid["slots"] or grid["courts"] or grid["booked"] or grid["closed"])
        return grid

    async def open_slot(self, court: Court, start: str) -> dict | None:
        """Click the free slot on this court starting at `start` (or the first one inside the wanted time)."""
        s = to_min(start)
        pick = next((x for x in court.slots if to_min(x["start"]) == s), None) or next(
            (x for x in court.slots if to_min(x["start"]) <= s < to_min(x["end"])), None)
        if pick is None:
            return None
        await self.b.page.locator(f'[data-tennis-n="{pick["n"]}"]').first.click(timeout=8000)
        await self.b._settle()
        await asyncio.sleep(1.0)
        return pick


def parse_want(a: dict, today: Date) -> Want | None:
    """From go_online's tennis fields: date (YYYY-MM-DD, "today", "tomorrow" or a weekday), from, until, book."""
    raw = str(a.get("date") or "").strip().lower()
    if not raw and not a.get("from"):
        return None
    if raw in ("", "today"):
        day = today
    elif raw == "tomorrow":
        day = Date.fromordinal(today.toordinal() + 1)
    else:
        try:
            day = datetime.strptime(raw[:10], "%Y-%m-%d").date()
        except ValueError:
            names = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
            if raw not in names:
                return None
            ahead = (names.index(raw) - today.weekday()) % 7
            day = Date.fromordinal(today.toordinal() + ahead)

    def t(x) -> str:
        m = re.match(r"^\s*(\d{1,2})(?::(\d{2}))?\s*$", str(x or ""))
        if not m:
            return ""
        h, mi = int(m.group(1)), int(m.group(2) or 0)
        if h < 7:
            h += 12  # "2" means two in the afternoon: nobody plays tennis at 2am
        return f"{h:02d}:{mi:02d}"
    court = a.get("court")
    try:
        court = int(court) if court not in (None, "") else None
    except (TypeError, ValueError):
        court = None
    return Want(day=day.isoformat(), start=t(a.get("from")), end=t(a.get("until")), book=bool(a.get("book")),
                court=court)
