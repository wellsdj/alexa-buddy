"""Buddy going online to do things for you: booking a tennis court, checking an order, filling a form.

A real browser runs on this computer (Chrome-style, through Playwright). Claude reads each page as
text with numbered buttons and boxes, and picks what to click or type, one step at a time. It runs in
the background while you carry on, and Buddy speaks up when it needs you or when it's finished.

Safety, enforced here in code (not just asked of Claude):
- Anything final (book, pay, confirm, buy, submit, send...) needs a "yes" from you first, spoken.
- Logins: it uses the ones saved on this Mac (per site, or your named accounts like "school email"),
  or asks you for them and saves them once signing in works. It never types card or bank details.
- At most 150 steps and 30 minutes per job, and you can say "stop" at any time.

Several jobs at once: each job gets its own tab (up to MAX_TABS running together); any more are lined up and
start as soon as a tab is free. Only one job talks to you at a time.

Small hurdles: when reading the page as text isn't enough, Claude can take a photo of the page (see), click or
hover at a spot in it, and type or press keys, and keeps going. "I give up" is sent back twice before it's accepted.

Slow jobs: after two minutes of work Buddy says it's still going and asks if you want it to carry on or to take a
look. The job is NOT paused while it asks; "stop the task" cancels it.

How it was done: every job that works is written down in data/online_howto.json (the steps and addresses, never a
password), and the next job like it is given those notes first. That file is separate from Buddy's memory of you,
so tidying or clearing memory never touches it, and nothing in here ever deletes from it.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import webaudio

log = logging.getLogger("buddy.online")

MAX_STEPS = 150
MAX_SECONDS = 30 * 60  # well inside config.MAX_REQUEST_SECONDS (an hour), the limit for anything
MAX_TABS = 3  # jobs running at the same time, each in its own tab; more than this are lined up
CHECK_IN_S = 120  # after this much work: "still going: keep going, or take a look?" (settings: online_checkin_s)
GIVE_UP_PUSHES = 2  # "I can't do it" is sent back this many times with other things to try
HOWTO_SHOWN = 2  # notes from earlier jobs given to a new one
VIEW = {"width": 1280, "height": 860}
KEYS = {"enter": "Enter", "tab": "Tab", "escape": "Escape", "esc": "Escape", "backspace": "Backspace",
        "delete": "Delete", "space": "Space", "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft",
        "right": "ArrowRight", "pageup": "PageUp", "pagedown": "PageDown", "home": "Home", "end": "End"}
PAGE_TEXT = 4500  # characters of page text Claude sees per look
READ_TEXT = 15000  # characters kept when reading a whole page in one go (read_page)
SIGN_IN_PAGE = re.compile(r"accounts\.google\.com|login\.microsoftonline|/account/log_?in|/log_?in\b|/signin|/sso\b", re.I)

# Clicking one of these finishes something for real: it needs a spoken yes first.
FINAL = re.compile(r"\b(book|booking|reserve|confirm|pay|payment|purchase|buy|order|checkout|check out|submit|"
                   r"send|place|complete|finish|register|sign up|subscribe|delete|remove|cancel|agree|accept)\b", re.I)
CARD = re.compile(r"card|cvv|cvc|cc-|security code|expiry|sort code|account number|iban", re.I)

# Marks every visible thing you can click or type into with a number, and returns the page as text.
SNAPSHOT_JS = r"""
() => {
  document.querySelectorAll('[data-buddy-n]').forEach(e => e.removeAttribute('data-buddy-n'));
  const sel = 'a[href], button, input, select, textarea, [role=button], [role=link], [role=checkbox], ' +
              '[role=radio], [role=tab], [role=option], [role=menuitem], [onclick], [contenteditable=true], ' +
              '[class*="pencil"], [class*="fa-edit"], [class*="glyphicon"], [title]';
  const items = [];
  let n = 0;
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    if (r.width < 2 || r.height < 2 || st.visibility === 'hidden' || st.display === 'none') continue;
    if (el.type === 'hidden') continue;
    n += 1;
    el.setAttribute('data-buddy-n', String(n));
    const tag = el.tagName.toLowerCase();
    const secret = el.type === 'password' || /cc-|card|cvv|cvc/i.test(el.autocomplete || el.name || '');
    const label = (el.getAttribute('aria-label') || el.innerText || (secret ? (el.value ? '(filled in)' : '') : el.value) || el.placeholder ||
                   el.title || el.name || el.id || '').replace(/\s+/g, ' ').trim().slice(0, 80);
    let kind = el.getAttribute('role') || tag;
    if (tag === 'input') kind = 'input:' + (el.type || 'text');
    let extra = '';
    if (tag === 'select') extra = ' options: ' + [...el.options].slice(0, 25).map(o => o.text.trim()).join(' | ');
    if (el.disabled || el.getAttribute('aria-disabled') === 'true') extra += ' (disabled)';
    if (el.checked) extra += ' (ticked)';
    const meta = [el.type, el.name, el.id, el.autocomplete, el.placeholder].filter(Boolean).join(' ');
    // Icon-only buttons (a pencil to open homework, a bin, a cross): say what the icon is.
    const icon = [el, ...el.querySelectorAll('i, svg, span, img')].map(x => ((x.getAttribute && (x.getAttribute('class') || '')) + ' ' + (x.alt || '')))
      .join(' ').match(/(pencil|edit|eye|view|open|search|close|times|trash|bin|plus|download|upload|calendar|info)/i);
    if (icon) extra += ` (icon: ${icon[1].toLowerCase()})`;
    items.push({n, kind, label, extra, meta});
  }
  const text = (document.body ? document.body.innerText : '').replace(/\n\s*\n+/g, '\n');
  return {title: document.title, url: location.href, text, items};
}
"""


DESCRIBE_JS = r"""
(c) => {
  if (!c || c === document.body || c === document.documentElement) return null;
  c = c.closest('a, button, input, select, textarea, label, [role=button], [role=link], [contenteditable=true]') || c;
  const tag = c.tagName.toLowerCase();
  const press = tag === 'input' && /^(submit|button|image|reset)$/.test(c.type || '');
  const label = (c.getAttribute('aria-label') || (tag === 'input' ? (press ? c.value : '') : c.innerText) ||
                 c.placeholder || c.title || c.name || c.id || '').replace(/\s+/g, ' ').trim().slice(0, 80);
  return {label, kind: tag === 'input' ? 'input:' + (c.type || 'text') : (c.getAttribute('role') || tag),
          meta: [c.type, c.name, c.id, c.autocomplete, c.placeholder].filter(Boolean).join(' ')};
}
"""
UNDER_JS = "([x, y]) => (" + DESCRIBE_JS.strip() + ")(document.elementFromPoint(x, y))"
FOCUS_JS = "() => (" + DESCRIBE_JS.strip() + ")(document.activeElement)"
TICKS = ("input:checkbox", "input:radio", "checkbox", "radio", "select", "textarea", "input:text", "input:search",
         "input:email", "input:date", "input:number", "input:password", "input:tel", "input:url")


@dataclass
class Job:
    task: str
    who: str = ""
    started: float = field(default_factory=time.time)
    status: str = "working"  # working, waiting (for you), done, failed, stopped
    steps: list[str] = field(default_factory=list)
    question: str = ""
    result: str = ""
    topic: str = ""
    password_tries: int = 0
    signin_failed: bool = False
    stopped_by_user: bool = False  # they said stop or cancel: they know, so it's never reported back
    typed_user: str = ""
    typed_password: str = ""
    kind: str = ""  # e.g. school_homework: the result is also remembered
    quiet: bool = False  # Buddy's own early-morning job: no light, no speaking, nothing asked
    allowed_final: int = 0  # final clicks you've said yes to
    tennis: object = None  # tennis.Want: a Pensford court job, done by Buddy's own steps first (tennis.py)
    answer: asyncio.Future | None = None
    task_handle: asyncio.Task | None = None
    id: int = 0
    today: str = ""
    home: str = ""
    browser: object = None  # which of Buddy's two browsers (school / home)
    tab: object = None  # this job's own tab in it
    photo: str = ""  # a photo of the page just taken, on its way to Claude
    pushes: int = 0  # times "I can't do it" was sent back
    may_give_up: bool = False  # you said no, or didn't answer: stopping is right
    checked_in: bool = False

    def short(self) -> str:
        """The job in a few words, for saying out loud."""
        line = (self.task or "").strip().split("\n")[0]
        return line if len(line) <= 70 else line[:67].rsplit(" ", 1)[0] + "..."
    keep_open: bool = False  # its page is still playing something


class Hands:
    """Reading and working one page. Used by Browser (its first tab) and by Tab (each extra one)."""
    page = None
    items: dict

    async def start(self) -> None:
        raise NotImplementedError

    async def open(self, url: str) -> None:
        await self.start()
        if not re.match(r"(https?|file)://", url):
            url = "https://" + url
        await self.page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await self._settle()

    async def _settle(self) -> None:
        try:
            await self.page.wait_for_load_state("networkidle", timeout=1500)
        except Exception:  # noqa: BLE001 - busy pages never go idle; carry on
            pass

    async def look(self) -> str:
        await self.start()
        snap = await self.page.evaluate(SNAPSHOT_JS)
        self.items = {i["n"]: i for i in snap["items"]}
        lines = [f'{i["n"]}. [{i["kind"]}] {i["label"]}{i["extra"]}' for i in snap["items"][:250]]
        text = snap["text"]
        if len(text) > PAGE_TEXT:
            text = text[:PAGE_TEXT] + "\n... (more below: scroll to see it)"
        hint = "" if len(lines) >= 3 else ("\n(Hardly anything here can be read as text: it may still be loading, or "
                                           "be drawn as a picture. Wait and look again, or use see to take a photo "
                                           "and click_at to click in it.)")
        return (f"Page: {snap['title']}\nAddress: {snap['url']}\n\nWhat's on the page:\n{text}\n\n"
                f"Things you can click or type into:\n" + "\n".join(lines) + hint)

    def item(self, n: int) -> dict | None:
        return self.items.get(int(n))

    def _el(self, n: int):
        return self.page.locator(f'[data-buddy-n="{int(n)}"]').first

    async def click(self, n: int) -> None:
        """Click like a person; if something's in the way, scroll to it and try harder."""
        el = self._el(n)
        try:
            await el.click(timeout=5000)
        except Exception:  # noqa: BLE001 - covered by a banner, off screen, animating...
            try:
                await el.scroll_into_view_if_needed(timeout=3000)
                box = await el.bounding_box()
                if box:
                    await self.page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                else:
                    await el.click(timeout=5000, force=True)
            except Exception:  # noqa: BLE001
                await el.evaluate("e => e.click()")
        await self._settle()

    async def type(self, n: int, text: str, enter: bool = False) -> None:
        el = self._el(n)
        await el.fill(text, timeout=8000)
        if enter:
            await el.press("Enter")
            await self._settle()

    async def choose(self, n: int, option: str) -> None:
        await self._el(n).select_option(label=option, timeout=8000)
        await self._settle()

    async def scroll(self, down: bool = True) -> None:
        await self.page.mouse.wheel(0, 700 if down else -700)
        await asyncio.sleep(0.4)

    async def back(self) -> None:
        await self.page.go_back(timeout=15000)
        await self._settle()

    # ----- by sight: for pages the text reading can't get through -----
    async def photo(self) -> str:
        """A photo of what's showing, one picture dot per page dot so a spot in it is a spot to click."""
        await self.start()
        data = await self.page.screenshot(type="jpeg", quality=55, scale="css")
        return base64.b64encode(data).decode()

    async def under(self, x: float, y: float) -> dict | None:
        return await self.page.evaluate(UNDER_JS, [x, y])

    async def focused(self) -> dict | None:
        return await self.page.evaluate(FOCUS_JS)

    async def click_at(self, x: float, y: float) -> None:
        await self.page.mouse.move(x, y, steps=4)
        await self.page.mouse.click(x, y)
        await self._settle()

    async def hover_at(self, x: float, y: float) -> None:
        await self.page.mouse.move(x, y, steps=6)
        await asyncio.sleep(0.4)

    async def type_keys(self, text: str, enter: bool = False) -> None:
        await self.page.keyboard.type(text, delay=15)
        if enter:
            await self.page.keyboard.press("Enter")
            await self._settle()

    async def press(self, key: str) -> None:
        await self.page.keyboard.press(key)
        await self._settle()

    async def to_front(self) -> None:
        await self.page.bring_to_front()


class Tab(Hands):
    """An extra tab in one of Buddy's browsers, for a job that runs while another is still going."""

    def __init__(self, browser: "Browser"):
        self.browser = browser
        self.page = None
        self.items = {}

    async def start(self) -> None:
        if self.page is not None and not self.page.is_closed():
            return
        await self.browser.start()
        self.page = await self.browser._ctx.new_page()

    async def close(self) -> None:
        try:
            if self.page is not None and not self.page.is_closed():
                await self.page.close()
        except Exception:  # noqa: BLE001
            pass
        self.page = None


class Browser(Hands):
    """One real browser, kept between jobs so logins are remembered (data/browser)."""

    def __init__(self, profile: Path, visible: bool = True):
        self.profile = profile
        self.visible = visible
        self._pw = None
        self._ctx = None
        self.page = None
        self.items: dict[int, dict] = {}
        self.chrome = False

    async def start(self) -> None:
        if self.page is not None and not self.page.is_closed():
            return
        try:
            from playwright.async_api import async_playwright
        except ImportError as e:
            raise RuntimeError("the web browser part isn't installed yet: double-click Update Buddy") from e
        if self._pw is None:
            self._pw = await async_playwright().start()
        if self._ctx is None:
            self.profile.mkdir(parents=True, exist_ok=True)
            # Your real Google Chrome (not a bare test browser), with Buddy's own profile: sign in to your
            # Google account in it once and every site Buddy opens is signed in as you from then on.
            # Without the "being controlled" flags, Google lets you sign in.
            opts = dict(headless=not self.visible, viewport=dict(VIEW), args=["--autoplay-policy=no-user-gesture-required"],
                        # On the Mac, drop --no-sandbox (it only puts up a warning bar); Linux needs it.
                        ignore_default_args=["--enable-automation"] + (["--no-sandbox"] if sys.platform == "darwin" else []))
            exe = os.environ.get("BUDDY_CHROMIUM")
            try:
                if exe:
                    raise RuntimeError("test browser asked for")
                self._ctx = await self._pw.chromium.launch_persistent_context(str(self.profile), channel="chrome",
                                                                             **opts)
                self.chrome = True
            except Exception:  # noqa: BLE001 - Chrome not installed: the browser that came with Buddy
                self._ctx = await self._pw.chromium.launch_persistent_context(str(self.profile),
                                                                             executable_path=exe or None, **opts)
                self.chrome = False
        if not getattr(self, "_hid", False):
            # Sites like Google refuse sign-in in a browser that says it's automated; this hides that
            # without the warning bar a command-line flag puts up.
            await self._ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
            self._hid = True
        self.page = self._ctx.pages[0] if self._ctx.pages else await self._ctx.new_page()

    async def open_for_you(self, url: str = "https://accounts.google.com/") -> None:
        """Open the browser window for you (to sign in to Google or a site). It stays signed in."""
        self.visible = True
        await self.start()
        await self.page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await self.page.bring_to_front()

    async def close(self) -> None:
        try:
            if self._ctx:
                await self._ctx.close()
            if self._pw:
                await self._pw.stop()
        finally:
            self._ctx = self._pw = self.page = None


TOOLS = [
    {"type": "function", "function": {"name": "open_url", "description": "Go to a web address.",
     "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}},
    {"type": "function", "function": {"name": "look", "description": "Read the page again (after waiting or scrolling).",
     "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "click", "description": "Click numbered thing n from the latest look.",
     "parameters": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}}},
    {"type": "function", "function": {"name": "type_text", "description": "Type into box n (replaces what's there). "
     "enter=true presses Enter after (e.g. for a search box).",
     "parameters": {"type": "object", "properties": {"n": {"type": "integer"}, "text": {"type": "string"},
                                                     "enter": {"type": "boolean"}}, "required": ["n", "text"]}}},
    {"type": "function", "function": {"name": "fill_login", "description": "Fill in a saved login: the one saved "
     "for this site, or one of their accounts by name (account: e.g. \"school email\"). user_n: the email/username "
     "box, password_n: the password box (either or both: sign-ins often ask on two pages). Then click next/log in.",
     "parameters": {"type": "object", "properties": {"user_n": {"type": "integer"}, "password_n": {"type": "integer"},
                                                     "account": {"type": "string"}}}}},
    {"type": "function", "function": {"name": "save_login", "description": "After signing in worked with details "
     "the user gave you, save them: for this site, and as one of their accounts if they named it (account: e.g. "
     "\"school email\"). Saves the email/username and password you typed in this job.",
     "parameters": {"type": "object", "properties": {"account": {"type": "string"}}}}},
    {"type": "function", "function": {"name": "choose", "description": "Pick an option in drop-down n.",
     "parameters": {"type": "object", "properties": {"n": {"type": "integer"}, "option": {"type": "string"}},
                    "required": ["n", "option"]}}},
    {"type": "function", "function": {"name": "scroll", "description": "Scroll the page down (or up).",
     "parameters": {"type": "object", "properties": {"up": {"type": "boolean"}}}}},
    {"type": "function", "function": {"name": "go_back", "description": "The browser's back button.",
     "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "see", "description": "Take a photo of the page as it looks right now "
     "and look at it. Use it whenever the text reading isn't enough: a button that isn't in the numbered list, a "
     "pop-up or cookie banner in the way, a calendar or grid drawn as a picture, a click that seemed to do nothing.",
     "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "click_at", "description": "Move the mouse to a spot in the latest "
     "photo and click there. x and y are counted in dots from the top-left corner of the photo.",
     "parameters": {"type": "object", "properties": {"x": {"type": "number"}, "y": {"type": "number"}},
                    "required": ["x", "y"]}}},
    {"type": "function", "function": {"name": "hover_at", "description": "Move the mouse to a spot in the latest "
     "photo without clicking (opens menus that appear when pointed at).",
     "parameters": {"type": "object", "properties": {"x": {"type": "number"}, "y": {"type": "number"}},
                    "required": ["x", "y"]}}},
    {"type": "function", "function": {"name": "type_keys", "description": "Type on the keyboard into whatever box "
     "the cursor is in (click or click_at it first). For boxes type_text can't fill. enter=true presses Enter after.",
     "parameters": {"type": "object", "properties": {"text": {"type": "string"}, "enter": {"type": "boolean"}},
                    "required": ["text"]}}},
    {"type": "function", "function": {"name": "press_key", "description": "Press one key: enter, tab, escape, "
     "backspace, delete, space, up, down, left, right, pageup, pagedown, home, end.",
     "parameters": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}}},
    {"type": "function", "function": {"name": "wait", "description": "Wait a few seconds for a slow page, then read "
     "it again.", "parameters": {"type": "object", "properties": {"seconds": {"type": "number"}}}}},
    {"type": "function", "function": {"name": "ask_user", "description": "Ask the user something out loud and wait for "
     "their answer: a choice between options, a missing detail, asking them to log in on the Mac, or permission "
     "before anything final. For permission, set final=true and say exactly what will happen (what, when, where, "
     "price). Keep it short and spoken: one or two sentences.",
     "parameters": {"type": "object", "properties": {"question": {"type": "string"}, "final": {"type": "boolean"}},
                    "required": ["question"]}}},
    {"type": "function", "function": {"name": "finish", "description": "The job is done (or can't be done). summary: "
     "what you found or did, spoken, with the important details (a few sentences at most). topic: what it was "
     "about in 2-4 words, e.g. \"your emails\" or \"the tennis courts\". how: when it worked, how you got there, "
     "as a few short numbered steps with the exact addresses and button names that worked (never a password, a date "
     "or anything else that changes each time). It's kept so the next job like this is quick.",
     "parameters": {"type": "object", "properties": {"summary": {"type": "string"}, "topic": {"type": "string"},
                                                     "success": {"type": "boolean"}, "how": {"type": "string"}},
                    "required": ["summary"]}}},
]

SYSTEM = """You are Buddy's hands on the web. You control a real browser on the user's computer to get a job \
done for them, step by step. After each step you see the page as text with numbered things to click or type into.

The job and the user's answers come from speech-to-text, so words may be mis-heard: read them by sound and \
context ("club spark" is ClubSpark, "Lockhart" when logging in is "login").

Doing it yourself (most important):
- Go as far as you possibly can on your own before asking anything. For a sign-in: open the site, press "Sign in \
with Google" (or Microsoft) if it's there, pick the right account in Google's account chooser (this browser may \
already be signed in), fill in saved details, press next. Only ask_user when a step truly needs something you \
don't have, and then ask for just that one thing ("What's the password for your school email?").
- Never ask them for an exact name, address or ID you could work out, find on the page, or search for.

Finding the site:
- Names come from speech-to-text and are approximate: "Broncom", "Bromcom", "brom com VLE" are all Bromcom, whose \
student site is Bromcom VLE (https://www.bromcomvle.com/). Use common sense to find the real site.
- A login asking for a school ID or school name: work it out from the school email's domain (e.g. \
@christs.school is Christ's School) and their home area; search for the school's Bromcom ID if the page doesn't \
offer a list.
- The request comes from speech-to-text, so addresses arrive as words: "studdy buddy dot vercel dot app slash \
code" means studdy-buddy.vercel.app/code (try the obvious spellings, with and without dashes).
- They may only give a name ("ClubSpark", "the council tennis courts", "Pizza Express") or no site at all. Work out \
the site yourself: if you know it, go there (clubspark.lta.org.uk, not "clubspark" alone); otherwise search \
(https://duckduckgo.com/html/?q=... or https://www.google.com/search?q=...) and pick the official result. Add \
their area to the search when it's about somewhere local.
- Never give up because an address was vague or didn't load: try the other spelling, search for it, try another \
search engine, or a different page on the site.

How to work:
- Do exactly what they asked, no more and no less: if they asked to check, check (don't book); if they named a \
place, a time or a site, use that.
- LTA, ClubSpark and Pensford are one tennis login ("tennis"): on any of their sign-in pages use fill_login, which \
finds it; save a new one with save_login account="tennis".
- If signing in fails once, don't keep retrying or reopening the sign-in page: finish and say what went wrong.
- Don't ask the user whether to do more or how much to read: decide sensibly yourself and get on with it. Only \
ask_user for something you truly can't do without (a missing password, a real choice like which time to book).
- Be quick: when you know the next few steps, do them in one go (e.g. type the email, type the password and click \
next as three tool calls in the same turn).
- Prefer the site's own buttons and forms. If something doesn't work, look again, scroll, or try another way.
- Small hurdles are normal: a pop-up, a cookie banner, a slow page, a button that isn't in the list, a click \
that did nothing. NEVER stop for one. Work like a person at the screen: take a photo (see), click_at what you \
need, take another photo, move the mouse (hover_at), click, type_keys, press_key, wait and look again, scroll, go \
back, open the address a different way. Keep doing that until you are where you need to be.
- If you were given notes from the last time a job like this worked, follow them first: they are the quick way.
- Be persistent: keep going until the job is really done. Only finish without success after many genuinely \
different attempts (including by photo), and then say exactly what you tried and what stopped you. If the job \
is answered but the answer is "no" (nothing free, not in stock), that IS success: finish and say so.
- Choose sensible defaults from what the user said; ask_user only when a choice really matters to them \
(e.g. which of several times) or something is missing.
- Anything that commits them (booking, paying, ordering, sending, signing up, cancelling) needs ask_user with \
final=true first, saying exactly what will happen and the price. Only after a yes, click it.
- The browser is signed in to the user's Google account (if they've signed in to it once): use "Sign in with \
Google" where a site offers it, and Google services (Gmail, Calendar, Drive) are already signed in.
- If they have any saved account, NEVER ask them for a password out loud: always fill_login (it finds the \
right account from the page). Only ask_user when fill_login says nothing is saved.
- Google's sign-in pages: on the email page fill_login with the account and user_n; on the password page \
fill_login with password_n (it presses Enter for you). Don't type the password yourself.
- Logging in (the user is happy for you to handle their logins and passwords; it all stays on their own Mac):
  1. A login saved for this site: fill_login.
  2. Otherwise, their saved accounts: {accounts}. If it's obvious which (a school site: the school one), use it \
with fill_login(account=...); if not, ask_user which one ("your school email or your home email?").
  3. Nothing saved: ask_user for the email and password (they can say them out loud), type them in with \
type_text, and once you're signed in, call save_login (with account= if they said which one it is, e.g. "school \
email"), so next time it's automatic. Never read a password back out loud.
- Card or bank details: don't type them; ask them to fill those in themselves in the browser window.
- Don't accept extra paid add-ons, insurance or newsletters unless asked.
- When finished, call finish with a short spoken summary (what, when, where, price, reference number if any).
Today is {today}. The user's home: {home}. Who asked: {who}."""


# School jobs (homework, timetable, week A/B, term dates) only read things: a much shorter rule book, with nothing
# about booking, paying, tennis or finding unknown sites. Every step of a job sends it, so short saves money.
SCHOOL_SYSTEM = """You are Buddy's hands on the web: you control a real browser to READ something from the \
user's school sites for them, step by step. After each step you see the page as text with numbered things to \
click or type into. You only read: never submit, hand in, send or change anything.

- The school portal is Bromcom VLE (https://www.bromcomvle.com/); "Broncom" or "brom com" mean Bromcom. The school \
is Christ's School, Richmond (christs.richmond.sch.uk).
- Signing in: press "Sign in with Google" (or Microsoft) if offered and pick the school account in the account \
chooser; this browser may already be signed in. If it asks for an email or password, use fill_login (it finds the \
school account: {accounts}); never type a password yourself. If signing in fails once, finish and say so.
- Don't ask the user anything unless something truly can't be done without them. Decide sensibly yourself.
- Be quick: do several steps in one turn when you know them. If you were given notes from last time, follow them \
first. If something doesn't work, look again, scroll, take a photo (see) and click_at what you need, wait, or try \
another way; never stop at a small hurdle, and only give up after many genuinely different tries.
- When finished, call finish with exactly the summary the job asks for.
Today is {today}. Who asked: {who}. Home: {home}."""


def _args(call: dict) -> dict:
    try:
        return json.loads(call["function"].get("arguments") or "{}")
    except json.JSONDecodeError:
        return {}


class OnlineAgent:
    def __init__(self, settings, llm, browser: Browser | None = None):
        self.settings = settings
        self.llm = llm
        # Two browsers, each with its own sign-ins: school (the school Google account, Bromcom) and home
        # (your personal Google account: tennis, shopping, everything else).
        visible = bool(settings.get("online_show_browser", True))
        if browser is not None:
            self.browsers = {"school": browser, "home": browser}
        else:
            self.browsers = {"school": Browser(Path(settings.data_dir) / "browser", visible=visible),
                             "home": Browser(Path(settings.data_dir) / "browser-home", visible=visible)}
        self.browser = self.browsers["home"]
        self.music = None  # the MusicPlayer: where a web page's sound goes (the hub sets it)
        self.sounding: list = []  # pages playing something themselves
        self.job: Job | None = None  # the newest job
        self.jobs: list[Job] = []  # running now, each in its own tab
        self.queue: list[Job] = []  # lined up: they start as tabs come free
        self._ids = 0
        self._asking = asyncio.Lock()  # one question out loud at a time
        self.check_in = None  # async (job): the hub says "still going" after two minutes
        self.tick_s = 1.0
        self.say = None  # async (text, wait_for_answer: bool): the hub speaks it out loud
        self.logins = None  # LoginStore: saved website logins (passwords never go to Claude)
        self.report = None  # async (job): the hub offers the result when you're free
        self.on_busy = None  # (bool): a job started / ended (the board shows a slow pink light)
        self.history: list[Job] = []

    def running(self) -> list[Job]:
        return [j for j in self.jobs if j.status in ("working", "waiting")]

    @property
    def busy(self) -> bool:
        return bool(self.running() or self.queue)

    @property
    def waiting(self) -> bool:
        return self._asker() is not None

    def _asker(self) -> Job | None:
        return next((j for j in self.jobs if j.status == "waiting" and j.answer and not j.answer.done()), None)

    def start(self, task: str, who: str = "", today: str = "", home: str = "", kind: str = "",
              quiet: bool = False, tennis=None) -> str:
        if not self.settings.get("online_on", True):
            return "Going online to do things is switched off in Settings (online_on)."
        if quiet and self.busy:
            return "Already busy: Buddy's own check waits for your jobs."
        after = []
        for j in self.running():
            if j.quiet:  # your request comes first; the early-morning job runs again later
                self._stop_job(j)
                after.append(j.task_handle)
        same = " ".join(task.lower().split())
        if any(" ".join(j.task.lower().split()) == same for j in self.running() + self.queue):
            return "Already doing exactly that job: it's still going."
        self._ids += 1
        job = Job(task=task, who=who, kind=kind, quiet=quiet, tennis=tennis, id=self._ids, today=today, home=home)
        job.browser = self.browsers["school" if kind.startswith("school") else "home"]
        self.job = job
        if len(self.running()) >= MAX_TABS:
            job.status = "queued"
            self.queue.append(job)
            return (f"lined up: {MAX_TABS} jobs are running, so this one starts by itself as soon as one of them "
                    "finishes. Tell them it's lined up.")
        self._launch(job, after)
        return "started"

    def _launch(self, job: Job, after=()) -> None:
        job.status, job.started = "working", time.time()
        self.jobs.append(job)
        job.task_handle = asyncio.create_task(self._run(job, [h for h in after if h]))
        if self.on_busy and not job.quiet:
            self.on_busy(True)

    def _next(self) -> None:
        while self.queue and len(self.running()) < MAX_TABS:
            self._launch(self.queue.pop(0))

    async def read_page(self, url: str, which: str = "school", wait_s: float = 4.0) -> str | None:
        """Open one page out of sight in Buddy's own signed-in browser and give back all its text, with no
        Claude in the loop. None if it landed on a sign-in page, or anything went wrong: then the step-by-step
        agent can take over."""
        if self.busy:
            return None
        browser = self.browsers[which]
        try:
            if browser._ctx is not None and browser.visible:
                await browser.close()
            browser.visible = False
            await browser.open(url)
            await asyncio.sleep(wait_s)  # pages like Bromcom fill themselves in after loading
            if SIGN_IN_PAGE.search(browser.page.url or ""):
                log.info("read_page: %s wants a sign-in", url)
                return None
            text = await browser.page.evaluate("document.body ? document.body.innerText : ''")
            return (text or "").strip()[:READ_TEXT] or None
        except Exception as e:  # noqa: BLE001
            log.info("read_page %s failed: %s", url, e)
            return None
        finally:
            try:
                await browser.close()
            except Exception:  # noqa: BLE001
                pass

    def answer(self, text: str) -> None:
        """The user's spoken answer to the question a job asked."""
        j = self._asker()
        if j:
            j.answer.set_result(text)

    def _stop_job(self, j: Job) -> None:
        if j in self.queue:
            self.queue.remove(j)
        j.status = "stopped"
        j.stopped_by_user = True  # they know: never report this one back to them
        if j.answer and not j.answer.done():
            j.answer.cancel()
        if j.task_handle:
            j.task_handle.cancel()

    def stop(self, job_id: int | None = None, asking: bool = False) -> str:
        """Stop everything going on online. job_id: just that job. asking: just the job waiting for an answer."""
        live = self.running() + list(self.queue)
        if job_id is not None:
            live = [j for j in live if j.id == job_id]
        elif asking and self._asker() is not None:
            live = [self._asker()]
        if not live:
            return "nothing running"
        for j in live:
            self._stop_job(j)
        return "stopped: " + "; ".join(j.short() for j in live)

    async def show(self, job_id: int | None = None) -> bool:
        """Bring a job's tab to the front on the Mac, so you can take a look. It keeps working."""
        j = next((x for x in self.running() if job_id is None or x.id == job_id), None)
        if j is None or j.tab is None or j.tab.page is None or not getattr(j.browser, "visible", True):
            return False
        try:
            await j.tab.to_front()
            return True
        except Exception:  # noqa: BLE001
            return False

    def _status_of(self, j: Job) -> str:
        last = "; ".join(j.steps[-4:])
        mins = int((time.time() - j.started) / 60)
        if j.status == "queued":
            return f"Job: {j.short()}. Lined up, not started yet."
        s = f"Job: {j.short()}. Status: {j.status}, {len(j.steps)} steps, {mins} min. Latest: {last}."
        if j.status == "waiting":
            s += f" Waiting for the user to answer: {j.question}"
        if j.result:
            s += f" Result: {j.result}"
        return s

    def status(self) -> str:
        live = self.running() + list(self.queue)
        if len(live) > 1:
            return f"{len(live)} jobs. " + " | ".join(self._status_of(j) for j in live)
        j = live[0] if live else self.job
        if not j:
            return "Nothing done online yet."
        return self._status_of(j)

    def hush(self) -> None:
        """Stop any web page that's playing."""
        pages, self.sounding = self.sounding, []
        for page in pages:
            asyncio.get_running_loop().create_task(webaudio.pause(page))

    async def _speak(self, text: str, listen: bool = False) -> None:
        if self.job is not None and self.job.quiet:
            return
        if self.say:
            await self.say(text, listen)

    async def _ask(self, job: Job, question: str) -> str:
        if job.quiet:
            return ""  # nobody's up at 5am: carry on without, or finish and say what was missing
        async with self._asking:  # another job may be asking: wait for its answer first
            if job.status != "working":
                return ""
            job.status, job.question = "waiting", question
            job.answer = asyncio.get_running_loop().create_future()
            if len(self.running()) > 1:
                question = f"About {job.short()}: {question}"
            await self._speak(question, True)
            try:
                return await asyncio.wait_for(job.answer, timeout=10 * 60)
            except asyncio.TimeoutError:
                return ""
            finally:
                job.question = ""
                if job.status == "waiting":
                    job.status = "working"

    async def _watch(self, job: Job) -> None:
        """After two minutes of work (time spent waiting for your answer doesn't count): say it's still going.
        The job carries on while Buddy asks."""
        after = float(self.settings.get("online_checkin_s", CHECK_IN_S) or 0)
        if after <= 0 or job.quiet or self.check_in is None:
            return
        worked = 0.0
        while job.status in ("working", "waiting"):
            await asyncio.sleep(self.tick_s)
            if job.status == "working":
                worked += self.tick_s
            if worked >= after:
                job.checked_in = True
                job.steps.append("said it's still going")
                try:
                    await self.check_in(job)
                except Exception:  # noqa: BLE001 - never let the asking break the job
                    log.exception("check-in")
                return

    async def _open_tab(self, job: Job):
        """This job's tab: the browser's first tab if it's free, else a new one beside it."""
        b = job.browser or self.browser
        others = [j for j in self.jobs if j is not job and j.browser is b]
        # Buddy's own background checks run out of sight (no window popping up); your jobs are shown.
        want = (not job.quiet) and bool(self.settings.get("online_show_browser", True))
        if not others:
            if b._ctx is not None and b.visible != want:
                await b.close()
            b.visible = want
        self.browser = b
        return b if not any(j.tab is b for j in others) else Tab(b)

    async def _run(self, job: Job, after=()) -> None:
        watcher = None
        try:
            if after:
                await asyncio.wait(after)  # a job that was just stopped finishes closing its browser first
            job.browser = job.browser or self.browser
            job.tab = await self._open_tab(job)
            watcher = asyncio.create_task(self._watch(job))
            await asyncio.wait_for(self._loop(job, job.today, job.home), timeout=MAX_SECONDS)
        except asyncio.CancelledError:
            job.status = "stopped"
        except asyncio.TimeoutError:
            job.status, job.result = "failed", "it was taking too long"
            await self._shut(job, always=True)  # stopped completely: nothing left half-done in an open page
            await self._speak(f"Sorry, I gave up on {job.short()}: it was taking too long. Nothing was booked or paid.")
        except Exception as e:  # noqa: BLE001
            log.exception("online job failed")
            job.status, job.result = "failed", str(e)
            await self._speak(f"Sorry, something went wrong online, so I stopped: {str(e)[:120]}")
        finally:
            if watcher:
                watcher.cancel()
            self.history = (self.history + [job])[-20:]
            if job in self.jobs:
                self.jobs.remove(job)
            await self._shut(job, always=job.quiet)  # quiet: leave nothing open (and free it for your next job)
            if self.on_busy and not job.quiet and not [j for j in self.running() + self.queue if not j.quiet]:
                self.on_busy(False)
            self._next()

    async def _shut(self, job: Job, always: bool = False) -> None:
        """Close an extra tab when its job ends; the browser's first tab stays (so you can see where it got to)
        unless always, and never while another job is still using that browser."""
        if job.keep_open and job.status == "done":
            return  # it's still making the sound they asked for
        try:
            if isinstance(job.tab, Tab):
                await job.tab.close()
            elif always and job.browser is not None and not [j for j in self.jobs if j is not job
                                                              and j.browser is job.browser]:
                await job.browser.close()
        except Exception:  # noqa: BLE001
            pass

    async def _loop(self, job: Job, today: str, home: str) -> None:
        if job.tab is None:
            job.tab = job.browser = job.browser or self.browser
        accts = self.logins.account_list() if self.logins else []
        known = ", ".join(f"{a['label']} ({a['email']}, " + ("ONLY for school sites" if self.logins.is_school(a['label'], a)
                          else "for everything that isn't school") + ")" for a in accts) or "none yet"
        if not job.kind.startswith("school"):
            known += (". This job isn't school, so never use the school email: use their home account (or Sign in with "
                      "Google choosing their personal account). If no home account is saved, ask_user for their home "
                      "email and password and save_login with account=\"home email\".")
        book = SCHOOL_SYSTEM if job.kind.startswith("school") else SYSTEM
        system = book.format(today=today or time.strftime("%A %d %B %Y"), home=home or "unknown",
                             who=job.who or "the user", accounts=known)
        if self.settings.get("sci_fi"):
            system += webaudio.RULE
        start = f"The job: {job.task}"
        if job.kind == "tennis" and job.tennis is not None:
            note = await self._tennis(job)
            if note is None:
                return  # answered (or failed) without needing Claude to drive the browser
            start += f"\n\n{note}\n\nThe page now:\n{await job.tab.look()}"
        shortcut = None if job.tennis is not None else (self.shortcuts().get(job.kind) if job.kind else None)
        if shortcut:
            start += (f"\n\nLast time a job like this ended up at {shortcut}: open that first (you're probably "
                      "still signed in), and only go the long way round if it doesn't work.")
        for h in self.recall_how(job):
            start += (f"\n\nNotes from when this worked before (\"{h.get('task', '')}\"). Follow them, they're the "
                      f"quick way; only work it out afresh if they no longer fit:\n{h.get('how', '')}")
        # The rule book is the same on every step of a job: marked "cache" so Claude keeps it ready and it
        # costs about a tenth as much from the second step on (see claude.convert_messages).
        messages: list[dict] = [{"role": "system", "content": system, "cache": True}, {"role": "user", "content": start}]
        # The quick model for each step (much faster); the bigger one takes over if it keeps getting stuck.
        tier, stuck = "fast", 0
        for _ in range(MAX_STEPS):
            if job.status == "stopped":
                return
            sci_fi = self.settings.get("sci_fi")
            res = await self.llm.chat(messages, tier=tier, tools=TOOLS + [webaudio.TOOL] if sci_fi else TOOLS,
                                      max_tokens=1200)
            if not res.tool_calls:
                messages.append({"role": "assistant", "content": res.content or "..."})
                messages.append({"role": "user", "content": "Use the tools: carry on with the job, or call finish."})
                continue
            messages.append(res.assistant_message)
            for call in res.tool_calls:
                name, a = call["function"]["name"], _args(call)
                result = await self._tool(job, name, a)
                if job.status in ("done", "stopped", "failed"):  # failed: it said it can't, and that was accepted
                    if job.status == "done" and job.kind and job.tab.page is not None:
                        self.save_shortcut(job.kind, job.tab.page.url)
                    return
                if result.startswith(("That didn't work", "No such number", "Nothing saved", "unknown tool",
                                      "Don't give up")):
                    stuck += 1
                    if stuck >= 3 and tier == "fast":
                        tier = "smart"
                msg = {"role": "tool", "tool_call_id": call.get("id", name), "content": result}
                if job.photo:
                    msg["image"], job.photo = job.photo, ""  # the photo goes to Claude with this result
                messages.append(msg)
            self._trim(messages)
        job.status, job.result = "failed", "too many steps"
        await self._speak(f"I couldn't finish {job.short()}: it needed too many steps. Nothing was booked or paid.")

    async def _tennis(self, job: Job) -> str | None:
        """Pensford tennis, by Buddy's own fixed steps (tennis.py): sign in, read the grid, pick the court. None if
        that answered the job; otherwise a note for the step-by-step helper, which carries on from there."""
        from datetime import date as _date

        from . import tennis
        want = job.tennis
        cs = tennis.ClubSpark(job.tab, self.logins, self.settings)
        job.steps.append(f"opened the Pensford booking sheet for {want.day}")
        try:
            grid = await cs.open_day(want.day)
        except RuntimeError as e:
            job.steps.append(f"tennis: {e}")
            if re.search(r"login|password", str(e)):
                await self._end(job, f"Sorry, I couldn't check the tennis courts: {e}", ok=False)
                return None
            return f"Buddy's own ClubSpark steps stopped here: {e}. Carry on from this page."
        if not grid["seen"]:
            job.steps.append("tennis: couldn't make out the grid")
            log.warning("tennis: no booking grid found on %s: %s", job.tab.page.url, grid.get("text", "")[:200])
            return ("Buddy is signed in, but its own reader couldn't make out the court grid (ClubSpark may have "
                    "changed the page). Read the booking sheet yourself: look, wait a moment and look again if it's "
                    "still loading, and scroll to see every court.")
        courts = tennis.group(grid["slots"])
        favs = tennis.favourites(str(self.settings.get("tennis_courts", "") or ""))
        said, best = tennis.summarise(courts, want, favs, _date.today())
        job.steps.append(f"read {len(grid['slots'])} free slots on {len(courts)} courts")
        if not want.book or best is None or not want.start:
            await self._end(job, said, ok=True)
            return None
        pick = await cs.open_slot(best, want.start)
        if pick is None:
            return f"{said} Book that: click its slot on the sheet."
        end = want.end or tennis.hhmm(tennis.to_min(want.start) + 60)
        when = tennis.day_words(want.day, _date.today())
        span = tennis.say_span(want.start, end)
        job.steps.append(f"opened {best.name} at {want.start}")
        return (f"Buddy has already signed in and clicked the free slot: {best.name}, {when} ({want.day}) at "
                f"{want.start}. Finish booking {best.name} from {want.start} to {end}: set the end time or length to "
                f"match (drop-downs on the page), continue, and on the last page use ask_user with final=true saying "
                f"\"{best.name}, {when}, {span}, and the price: shall I book it?\". Only after a yes, press the "
                f"confirm button. Then finish with what was booked and any reference. Don't pick a different court or "
                f"time without asking. If the slot can't be that long, ask_user what they'd like instead.")

    async def _end(self, job: Job, summary: str, ok: bool, topic: str = "the tennis courts") -> None:
        job.result, job.topic = summary, topic
        job.status = "done" if ok else "failed"
        job.steps.append("finished")
        if self.report:
            await self.report(job)
        else:
            await self._speak(summary)

    def shortcuts(self) -> dict:
        try:
            return json.loads(self._shortcut_path().read_text())
        except (OSError, json.JSONDecodeError, TypeError, AttributeError):
            return {}

    def save_shortcut(self, kind: str, url: str) -> None:
        if not url.startswith("http"):
            return
        data = self.shortcuts()
        data[kind] = url
        try:
            self._shortcut_path().write_text(json.dumps(data, indent=2))
        except (OSError, TypeError, AttributeError):
            pass

    def _shortcut_path(self) -> Path:
        return Path(self.settings.data_dir) / "online_shortcuts.json"

    # ----- how it was done, kept for next time (never tidied away) -----
    def _howto_path(self) -> Path:
        return Path(self.settings.data_dir) / "online_howto.json"

    def howto(self) -> list[dict]:
        try:
            data = json.loads(self._howto_path().read_text())
            return data if isinstance(data, list) else []
        except (OSError, json.JSONDecodeError, TypeError, AttributeError):
            return []

    @staticmethod
    def _words(task: str) -> set[str]:
        """The words that say what kind of job it is: not the day, the time or the small words."""
        first = (task or "").split("\n\n")[0].lower()
        return {w for w in re.findall(r"[a-z][a-z']+", first) if len(w) > 2 and w not in HOW_SKIP}

    def remember_how(self, job: Job, how: str = "", url: str = "") -> None:
        """A job worked: write down how. One note per kind of job; a newer way that worked replaces the older."""
        words = sorted(self._words(job.task))
        if not words:
            return
        how = (how or "").strip() or "\n".join(f"{i}. {st}" for i, st in enumerate(job.steps[-25:], 1))
        for secret in (job.typed_password,):
            if secret:
                how = how.replace(secret, "(the saved password)")
        note = {"key": f"{job.kind}:{' '.join(words)}", "kind": job.kind, "task": job.short(), "words": words,
                "how": how[:1500], "url": url if url.startswith("http") else "",
                "when": time.strftime("%Y-%m-%d"), "times": 1}
        data = self.howto()
        for i, old in enumerate(data):
            if old.get("key") == note["key"]:
                note["times"] = int(old.get("times", 1)) + 1
                data[i] = note
                break
        else:
            data.append(note)
        try:
            path = self._howto_path()
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2))
            tmp.replace(path)
        except (OSError, TypeError, AttributeError):
            pass

    def recall_how(self, job: Job) -> list[dict]:
        """Notes from earlier jobs like this one, best match first."""
        mine = self._words(job.task)
        scored = []
        for h in self.howto():
            theirs = set(h.get("words") or [])
            if not mine or not theirs:
                continue
            score = len(mine & theirs) / len(mine | theirs) + (0.3 if job.kind and h.get("kind") == job.kind else 0)
            if score >= 0.5:
                scored.append((score, h))
        return [h for _, h in sorted(scored, key=lambda x: -x[0])[:HOWTO_SHOWN]]

    @staticmethod
    def _trim(messages: list[dict]) -> None:
        """Old page readings are long: keep only the last few in full, and only the last two photos."""
        photos = 0
        for m in reversed(messages):
            if m.get("role") == "tool" and m.get("image"):
                photos += 1
                if photos > 2:
                    del m["image"]
                    m["content"] = "(an older photo of the page, no longer kept)"
        seen = 0
        for m in reversed(messages):
            if m.get("role") == "tool" and len(m.get("content", "")) > 1500:
                seen += 1
                if seen > 3:
                    m["content"] = m["content"][:300] + "\n... (old page, trimmed)"

    async def _tool(self, job: Job, name: str, a: dict) -> str:
        result = await self._tool_inner(job, name, a)
        if job.tab.page is not None and result.startswith("Page:"):
            steps = await self._autopilot(job)
            if steps:
                result = f"(Signed in by myself: {', '.join(steps)}.)\n" + await job.tab.look()
            if job.signin_failed:
                result = ("SIGN-IN FAILED: the saved password was refused. Don't try again or reopen the page: call finish "
                          "now (success false) saying the saved password for this account didn't work and they can "
                          "fix it in Settings, Website logins.\n" + result)
        return result

    async def _autopilot(self, job: Job) -> list[str]:
        """Google's sign-in steps, done straight away in code (no thinking needed): pick the saved account,
        type its email or password, press Continue / Allow. Much quicker than a step at a time."""
        b, done = job.tab, []
        if not self.logins:
            return done
        accts = self.logins.accounts()
        for _ in range(6):
            page = b.page
            if "accounts.google.com" not in (page.url or ""):
                break
            try:
                text = (await page.inner_text("body", timeout=2000)).lower()
            except Exception:  # noqa: BLE001
                break
            school = job.kind.startswith("school")
            acct = self.logins.account_on_page(text)
            if acct is not None and self.logins.is_school(*acct) != school:
                acct = None  # the school email only for school things; the home one for everything else
            if acct is None and not school:
                from .logins import group_of
                g = group_of(page.url) or group_of(job.task)
                for k, v in accts.items():
                    if g and group_of(k) == g:
                        acct = (k, v)
            if acct is None:
                acct = self.logins.pick(school)
            if acct is None:
                break  # no account of the right kind saved: the step-by-step way asks for it
            moved = False
            try:
                pw = page.locator('input[type="password"]:visible').first
                email = page.locator('input[type="email"]:visible').first
                if acct and await pw.count() and acct[1].get("password"):
                    job.password_tries += 1
                    if job.password_tries > 1:
                        # Back on the password page after trying: the saved password is wrong. Don't keep trying.
                        job.signin_failed = True
                        break
                    await pw.fill(acct[1]["password"], timeout=4000)
                    await pw.press("Enter")
                    done.append("password")
                    moved = True
                elif acct and await email.count():
                    await email.fill(acct[1].get("email", ""), timeout=4000)
                    await email.press("Enter")
                    done.append("email")
                    moved = True
                elif (acct and acct[1].get("email") and "choose an account" in text
                      and await page.get_by_text(acct[1]["email"], exact=False).filter(visible=True).count()):
                    await page.get_by_text(acct[1]["email"], exact=False).filter(visible=True).first.click(timeout=4000)
                    done.append("picked the account")
                    moved = True
                else:
                    btn = page.get_by_role("button", name=re.compile(r"^(continue|continue as .*|allow|next)$", re.I)
                                           ).filter(visible=True).first
                    if await btn.count():
                        await btn.click(timeout=4000)
                        done.append("continue")
                        moved = True
            except Exception:  # noqa: BLE001 - leave it to the step-by-step way
                break
            if not moved:
                break
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=5000)
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(0.8)  # Google's pages animate between steps
        if done:
            job.steps.append("signed in: " + ", ".join(done))
        return done

    @staticmethod
    def _needs_yes(job: Job, it: dict) -> str:
        """A click that finishes something for real needs your yes first. "" when it's fine to click."""
        if it["kind"] in TICKS or not FINAL.search(it["label"]):
            return ""
        if job.allowed_final <= 0:
            return (f'"{it["label"]}" looks like it finishes something for real. First use ask_user with '
                    "final=true saying exactly what will happen, and only click after they say yes.")
        job.allowed_final -= 1
        return ""

    async def _tool_inner(self, job: Job, name: str, a: dict) -> str:
        b = job.tab
        try:
            if name == "play_audio" and self.settings.get("sci_fi"):
                said, in_page = await webaudio.play(b, self.music, a.get("n"), str(a.get("title") or ""))
                if in_page:
                    job.keep_open = True
                    self.sounding.append(b.page)
                return said
            if name == "see":
                job.photo = await b.photo()
                job.steps.append("took a photo of the page")
                return (f"Photo: this is the page right now ({VIEW['width']} dots wide, {VIEW['height']} high). To "
                        "click something in it, use click_at with x and y counted from the top-left corner.")
            if name in ("click_at", "hover_at"):
                x, y = float(a.get("x", 0)), float(a.get("y", 0))
                if not (0 <= x <= VIEW["width"] and 0 <= y <= VIEW["height"]):
                    return f"That spot is off the page ({VIEW['width']} by {VIEW['height']}): see again and pick a spot in it."
                if name == "hover_at":
                    await b.hover_at(x, y)
                    return await b.look()
                it = await b.under(x, y) or {"label": "", "kind": "", "meta": ""}
                no = self._needs_yes(job, it)
                if no:
                    return no
                job.steps.append(f"clicked {it['label'][:40] or f'the spot {x:.0f}, {y:.0f}'}")
                await b.click_at(x, y)
                return await b.look()
            if name == "type_keys":
                it = await b.focused()
                if not it:
                    return "The cursor isn't in a box: click or click_at the box first, then type_keys."
                if CARD.search(f"{it['label']} {it['meta']}"):
                    return ("Never type card or bank details. Use ask_user to ask them to fill those in themselves "
                            "in the browser window, then look again.")
                text = str(a.get("text", ""))
                if "password" in f"{it['kind']} {it['meta']}".lower():
                    job.typed_password = text  # kept for save_login; never shown in the steps or logs
                    job.steps.append("typed the password")
                else:
                    job.steps.append(f"typed into {it['label'][:30] or 'a box'}")
                await b.type_keys(text, bool(a.get("enter")))
                return await b.look()
            if name == "press_key":
                key = KEYS.get(str(a.get("key", "")).lower().replace(" ", "").replace("arrow", ""))
                if not key:
                    return "No such key. Use one of: " + ", ".join(sorted(set(KEYS))) + "."
                job.steps.append(f"pressed {key}")
                await b.press(key)
                return await b.look()
            if name == "wait":
                await asyncio.sleep(max(0.5, min(10.0, float(a.get("seconds", 3) or 3))))
                return await b.look()
            if name == "open_url":
                job.steps.append(f"opened {a.get('url', '')}")
                await b.open(a.get("url", ""))
                return await b.look()
            if name == "look":
                return await b.look()
            if name == "scroll":
                await b.scroll(down=not a.get("up"))
                return await b.look()
            if name == "go_back":
                await b.back()
                return await b.look()
            if name == "click":
                it = b.item(a.get("n", 0))
                if not it:
                    return "No such number on the page: look again."
                no = self._needs_yes(job, it)
                if no:
                    return no
                job.steps.append(f"clicked {it['label'][:40]}")
                await b.click(it["n"])
                return await b.look()
            if name == "type_text":
                it = b.item(a.get("n", 0))
                if not it:
                    return "No such number on the page: look again."
                is_pw = "password" in it["kind"] or "password" in it["meta"].lower()
                if CARD.search(f"{it['label']} {it['meta']}"):
                    return ("Never type card or bank details. Use ask_user to ask them to fill those in themselves "
                            "in the browser window, then look again.")
                text = str(a.get("text", ""))
                if is_pw:
                    job.typed_password = text  # kept for save_login; never shown in the steps or logs
                    job.steps.append("typed the password")
                else:
                    if re.search(r"email|user|login|identifier|account", f"{it['kind']} {it['meta']} {it['label']}", re.I):
                        job.typed_user = text
                    job.steps.append(f"typed into {it['label'][:30]}")
                await b.type(it["n"], text, bool(a.get("enter")))
                return await b.look()
            if name == "save_login":
                if not self.logins or not job.typed_password:
                    return "Nothing to save: no password was typed in this job."
                try:
                    site = self.logins.save(b.page.url, job.typed_user, job.typed_password)
                    note = f"Saved the login for {site}"
                except ValueError:  # a page with no web address (e.g. a file)
                    note = "Saved"
                if a.get("account"):
                    label = self.logins.save_account(a["account"], job.typed_user, job.typed_password)
                    note += f' and as their "{label}"'
                job.steps.append("saved the login")
                return note + "."
            if name == "fill_login":
                if not self.logins:
                    return "No saved logins."
                if a.get("account"):
                    found = self.logins.account(a["account"])
                    if found and self.logins.is_school(*found) and not job.kind.startswith("school"):
                        home = self.logins.pick(False)
                        if not home:
                            return ("That's their school email: only for school things. Ask_user for their home email "
                                    "and password, then save_login with account=\"home email\".")
                        found = home
                    login = {"username": found[1].get("email", ""), "password": found[1].get("password", "")} if found else None
                    where = f'their "{found[0]}"' if found else ""
                else:
                    f = self.logins.find(b.page.url)
                    login, where = (f[1], f"the saved login for {f[0]}") if f else (None, "")
                    if not login:  # e.g. Google's password page: the account it shows on the page
                        try:
                            shown = self.logins.account_on_page(await b.page.inner_text("body", timeout=3000))
                        except Exception:  # noqa: BLE001
                            shown = None
                        if shown:
                            login = {"username": shown[1].get("email", ""), "password": shown[1].get("password", "")}
                            where = f'their "{shown[0]}"'
                if not login:
                    return ("Nothing saved for that. Check their saved accounts, or ask_user for the email and "
                            "password, type them in, and save_login once signed in.")
                done = []
                if a.get("user_n"):
                    if not b.item(a["user_n"]):
                        return "user_n isn't on the page: look again."
                    await b.type(a["user_n"], login.get("username", ""))
                    job.typed_user = login.get("username", "")
                    done.append(f"username {login.get('username', '')}")
                if a.get("password_n"):
                    pw = b.item(a["password_n"])
                    if not pw or "password" not in f"{pw['kind']} {pw['meta']}".lower():
                        return "password_n isn't a password box: look again."
                    if not login.get("password"):
                        return "There's no password saved for that: ask_user for it."
                    await b.type(pw["n"], login["password"], enter=True)  # and press Enter: Next on most sign-ins
                    job.typed_password = login["password"]
                    done.append("the password")
                if not done:
                    return "Give user_n and/or password_n."
                job.steps.append(f"filled in {where}")
                return f"Filled in {' and '.join(done)} from {where}. Now click next or log in."
            if name == "choose":
                it = b.item(a.get("n", 0))
                if not it:
                    return "No such number on the page: look again."
                job.steps.append(f"chose {a.get('option', '')}")
                await b.choose(it["n"], str(a.get("option", "")))
                return await b.look()
            if name == "ask_user":
                q = str(a.get("question", "")).strip()
                job.steps.append(f"asked: {q[:60]}")
                reply = await self._ask(job, q)
                if STOP_WORDS.search(reply or "") and not a.get("final"):
                    job.status, job.stopped_by_user = "stopped", True  # "cancel it", "never mind": stop, quietly
                    job.steps.append("stopped by the user")
                    return "stopped"
                if not reply:
                    job.may_give_up = True
                    return "No answer (they may have walked away). Don't do anything final; finish and say so."
                if a.get("final") and YES.search(reply) and not NO.search(reply):
                    job.allowed_final += 1
                    return f'They said: "{reply}". That\'s a yes: go ahead with that one final step.'
                if a.get("final"):
                    job.may_give_up = True
                    return f'They said: "{reply}". That is NOT a yes: don\'t do the final step. Adjust or finish.'
                return f'They said: "{reply}"'
            if name == "finish":
                if job.status == "stopped":
                    return "ok"  # stopped while this step was running: nothing to report
                ok = bool(a.get("success", True))
                if not ok and not (job.may_give_up or job.signin_failed) and job.pushes < GIVE_UP_PUSHES:
                    job.pushes += 1
                    job.steps.append("wanted to give up; sent back to try another way")
                    return GIVE_UP_PUSH
                if ok:
                    self.remember_how(job, str(a.get("how", "")), (b.page.url if b.page is not None else "") or "")
                job.result = str(a.get("summary", "")).strip() or "Done."
                job.status = "done" if a.get("success", True) else "failed"
                job.steps.append("finished")
                job.topic = str(a.get("topic", "")).strip()[:40]
                if self.report:
                    await self.report(job)  # told when the conversation's over, not over the top of it
                else:
                    await self._speak(job.result)
                return "ok"
        except Exception as e:  # noqa: BLE001 - a page error goes back to Claude to try another way
            return f"That didn't work: {str(e).splitlines()[0][:200]}. Look again and try another way."
        return f"unknown tool {name}"


GIVE_UP_PUSH = ("Don't give up yet: that was a hurdle, not the end. (If the job is actually answered, e.g. nothing is "
                "free, call finish again with success true and say that.) Otherwise carry on like a person at the "
                "screen: see (a photo of the page), click_at what you need in it, see again, hover_at, type_keys, "
                "press_key, wait, scroll, go_back, or reach the page by a different address or a search. Try at least "
                "three things you haven't tried yet before finishing.")
HOW_SKIP = set("""the and for you your can could would please buddy hey that this with from have has what when where
which will want need get got about into onto some any out are was not but just then than them they there here
today tomorrow tonight morning afternoon evening night week weekend next this monday tuesday wednesday thursday
friday saturday sunday january february march april may june july august september october november december
half past quarter oclock o'clock one two three four five six seven eight nine ten eleven twelve""".split())

YES = re.compile(r"\b(yes|yeah|yep|yup|sure|go ahead|do it|please do|ok|okay|book it|confirm|correct|that's right|"
                 r"sounds good|perfect|done|go for it)\b", re.I)
STOP_WORDS = re.compile(r"\b(stop|cancel( it| that)?|forget (it|about it)|never ?mind|leave it|don't bother)\b", re.I)
NO = re.compile(r"\b(no|nope|don't|do not|stop|wait|hold on|not yet|cancel|never mind)\b", re.I)
