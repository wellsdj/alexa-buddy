"""Tennis at Pensford, done by Buddy's own steps (buddy/tennis.py).

What went wrong before (Nov 2026): Buddy said no courts were free when there were (it read the page before the
grid loaded), got stuck on ClubSpark's extra "Login" button, tried the school email, and ignored "court 4, 5 or 6,
2 till half 3". These tests run a pretend ClubSpark (same web addresses, served inside the test browser: no
internet) through the whole thing: sign in, read the grid, pick the court.
"""
import asyncio
from datetime import date
from urllib.parse import urlparse

import pytest

from buddy import tennis
from buddy.logins import LoginStore
from buddy.online import Browser, OnlineAgent

TODAY = date(2026, 12, 5)  # a Saturday

# ---------- the plain parts: no browser ----------


def test_wanted_day_and_times_from_what_was_said():
    w = tennis.parse_want({"date": "today", "from": "14:00", "until": "15:30", "book": True}, TODAY)
    assert (w.day, w.start, w.end, w.book) == ("2026-12-05", "14:00", "15:30", True)
    assert tennis.parse_want({"date": "tomorrow", "from": "2"}, TODAY).start == "14:00"  # "2" is the afternoon
    assert tennis.parse_want({"date": "monday"}, TODAY).day == "2026-12-07"
    assert tennis.parse_want({"date": "2026-12-10", "from": "9:30"}, TODAY).start == "09:30"
    assert tennis.parse_want({}, TODAY) is None  # nothing to go on: the step-by-step helper works it out


def _slots(*rows):
    return [{"n": i, "court": c, "start": a, "end": b, "price": "£8"} for i, (c, a, b) in enumerate(rows, 1)]


def test_favourite_courts_come_first_and_the_whole_time_must_be_free():
    courts = tennis.group(_slots(("Court 1", "14:00", "15:00"), ("Court 1", "15:00", "16:00"),
                                 ("Court 5", "14:00", "15:00"),  # free 2-3 only: not long enough for 2-3:30
                                 ("Court 6", "14:00", "15:00"), ("Court 6", "15:00", "16:00")))
    want = tennis.Want(day="2026-12-05", start="14:00", end="15:30", book=True)
    said, best = tennis.summarise(courts, want, [4, 5, 6], TODAY)
    assert best.name == "Court 6"  # a favourite with the whole time free, before court 1
    assert said == "Court 6 is free today from 2 till half 3, and so is court 1."
    assert "Court 5" not in said


def test_nothing_free_for_the_time_offers_the_nearest():
    courts = tennis.group(_slots(("Court 4", "16:00", "17:00"), ("Court 4", "17:00", "18:00")))
    said, best = tennis.summarise(courts, tennis.Want(day="2026-12-06", start="14:00", end="15:00"), [4, 5, 6], TODAY)
    assert best is None and "Nothing's free for 2 till 3 tomorrow" in said and "Court 4 is free from about 4 till 6" in said


def test_any_time_lists_favourites_first():
    courts = tennis.group(_slots(("Court 2", "10:00", "11:00"), ("Court 5", "18:00", "19:00")))
    said, _ = tennis.summarise(courts, tennis.Want(day="2026-12-05"), [4, 5, 6], TODAY)
    assert "court 5" in said and "court 2" in said


def test_any_time_is_short_and_general_then_asks_when():
    """Heard, not read: "in the afternoon, courts 5, 1 and 2", not every court with every slot (Dec 2026)."""
    rows = [(f"Court {n}", f"{h}:00", f"{h + 1}:00") for n in range(1, 7) for h in range(9, 21)]
    courts = tennis.group(_slots(*rows))
    said, _ = tennis.summarise(courts, tennis.Want(day="2026-12-05"), [5], TODAY)
    assert "in the afternoon, courts 5, 1 and 2" in said
    assert said.endswith("What time are you thinking of playing?")
    assert ":" not in said.split("free:")[1] and "till" not in said  # no times read out, slot by slot
    assert len(said.split()) < 40


def test_a_time_names_the_other_free_courts_briefly():
    courts = tennis.group(_slots(("Court 1", "14:00", "15:00"), ("Court 2", "14:00", "15:00"),
                                 ("Court 3", "14:00", "15:00")))
    said, best = tennis.summarise(courts, tennis.Want(day="2026-12-05", start="14:00"), [], TODAY)
    assert said == "Court 1 is free today from 2 till 3, and so are courts 2 and 3."


def test_an_account_called_lta_is_the_tennis_login(tmp_path):
    store = LoginStore(tmp_path)
    store.save_account("lta", "test-player", "pw")
    assert store.find("https://auth.clubspark.uk/account/signin")[1]["password"] == "pw"
    assert store.find(tennis.SITE)[1]["username"] == "test-player"
    # The LTA sign-in page itself: the step-by-step helper must find the same login there (it asked out loud before).
    assert store.find("https://mylta.my.site.com/s/login/")[1]["username"] == "test-player"


def test_sign_in_pages_are_spotted():
    assert tennis.on_sign_in("https://auth.clubspark.uk/account/signin?ReturnUrl=x")
    assert tennis.on_sign_in("https://clubspark.lta.org.uk/PensfordTennisClub/Account/SignIn?returnUrl=x")
    assert tennis.on_sign_in("https://login.lta.org.uk/s/login")
    assert tennis.on_sign_in("https://mylta.my.site.com/s/login/")
    assert not tennis.on_sign_in(tennis.sheet_url("2026-12-05"))


# ---------- the whole thing in a browser, against a pretend ClubSpark ----------

pw = pytest.importorskip("playwright")

SIGNIN = """<html><title>Sign in</title><body><h1>Sign in to book or manage your upcoming bookings</h1>
<form method="get" action="/issue/hrd/select"><button type="submit" name="idp" value="LTA2">Login</button></form>
<a href="#">Login with another method</a></body></html>"""

# Like the real LTA page (mylta.my.site.com, Dec 2026): the username box has only a placeholder, and "Log in" is a
# plain button run by script (Enter does nothing). The old code missed both and gave up on the sign-in.
LTA = """<html><title>Login</title><body><h1>Log in to your LTA account</h1>
<p id="err">{err}</p>
<input class="slds-input" type="text" placeholder="Username">
<input class="slds-input" type="password" placeholder="Password"><button type="button">Show</button>
<button type="button" onclick="location.href='/done?username='+encodeURIComponent(document.querySelector('[placeholder=Username]').value)
  +'&password='+encodeURIComponent(document.querySelector('[type=password]').value)">Log in</button>
<button type="button">Create an account</button></body></html>"""

# The grid draws itself 1.5 s after the page loads, like the real one (that's what fooled Buddy before).
GRID = """<html><title>Book by date</title><body><h1>Pensford Tennis Club</h1><div id="sheet">Loading...</div>
<script>
const free = {free};
setTimeout(() => {
  let html = '';
  for (let c = 1; c <= 6; c++) {
    html += `<div class="resource" data-resource-name="Court ${c}"><div class="resource-header">Court ${c}</div>`;
    for (let h = 14; h < 17; h++) {
      const t = `${h}:00 - ${h+1}:00`;
      if ((free[c] || []).includes(h))
        html += `<div class="resource-interval"><a class="book-interval not-booked" href="#"
                  onclick="window.picked='Court ${c} ${h}'; return false;"><span>Book at ${t}</span>
                  <span class="cost">£8.00</span></a></div>`;
      else html += `<div class="resource-interval"><div class="booking unavailable">Unavailable</div></div>`;
    }
    html += '</div>';
  }
  document.getElementById('sheet').innerHTML = html;
}, 1500);
</script></body></html>"""


def fake_clubspark(free: dict, password: str = "secret"):
    state = {"signed_in": False, "logins": 0}

    async def handle(route):
        url = route.request.url
        u = urlparse(url)
        html = lambda body: route.fulfill(status=200, content_type="text/html", body=body)  # noqa: E731
        go = lambda to: route.fulfill(status=200, content_type="text/html",  # noqa: E731
                                      body=f'<html><body><script>location.replace("{to}")</script></body></html>')
        if u.hostname == "clubspark.lta.org.uk" and "/Booking/BookByDate" in u.path:
            if not state["signed_in"]:
                return await go("https://auth.clubspark.uk/account/signin?ReturnUrl=%2fbook")
            return await html(GRID.replace("{free}", str(free).replace("'", '"')))
        if u.hostname == "auth.clubspark.uk" and u.path.startswith("/account/signin"):
            return await html(SIGNIN)
        if u.hostname == "auth.clubspark.uk" and u.path == "/issue/hrd/select":
            return await go("https://mylta.my.site.com/s/login/")
        if u.hostname == "mylta.my.site.com" and u.path == "/s/login/":
            return await html(LTA.replace("{err}", ""))
        if u.hostname == "mylta.my.site.com" and u.path == "/done":
            q = dict(x.split("=", 1) for x in u.query.split("&") if "=" in x)
            state["logins"] += 1
            from urllib.parse import unquote
            q = {k: unquote(v) for k, v in q.items()}
            state["user"] = q.get("username")
            if q.get("password") != password:
                return await html(LTA.replace("{err}", "Incorrect username or password. Try again."))
            state["signed_in"] = True
            return await go("https://clubspark.lta.org.uk/PensfordTennisClub/Booking/BookByDate")
        if u.scheme in ("http", "https"):
            return await route.fulfill(status=404, body="not here")
        return await route.continue_()  # about:blank, data: and the like
    return state, handle


def run_tennis(tmp_path, want, free, saved_password="secret", script=None, answers=()):
    store = LoginStore(tmp_path)
    store.save_account("lta", "test-player", saved_password)
    llm = script
    agent = OnlineAgent({"online_on": True, "online_show_browser": False, "tennis_courts": "4, 5, 6"}, llm,
                        Browser(tmp_path / "profile", visible=False))
    agent.logins = store
    said, answers = [], list(answers)

    async def say(text, listen):
        said.append(text)
        if listen:
            asyncio.get_running_loop().call_later(0.05, agent.answer, answers.pop(0))
    agent.say = say
    state, handle = fake_clubspark(free)

    async def go():
        try:
            await agent.browser.start()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no browser here: {str(e)[:80]}")
        # Every request goes to the pretend site, and anything else is refused: the tests never touch the internet
        # (once a redirect slipped through to the real ClubSpark sign-in page).
        await agent.browser._ctx.route("**/*", handle)
        agent.start("tennis at Pensford", kind="tennis", tennis=want)
        await agent.job.task_handle
        picked = await agent.browser.page.evaluate("window.picked || ''")
        await agent.browser.close()
        return picked
    picked = asyncio.run(go())
    return agent.job, said, state, picked


def test_checks_courts_signing_in_by_itself_with_no_claude(tmp_path):
    want = tennis.Want(day=date.today().isoformat(), start="14:00", end="15:00")  # "today", whatever day it runs
    job, said, state, _ = run_tennis(tmp_path, want, {2: [14], 5: [14, 15], 6: [16]})
    assert state["logins"] == 1 and job.status == "done"
    assert state["user"] == "test-player"  # the username box (placeholder only) was filled in
    assert said == ["Court 5 is free today from 2 till 3, and so is court 2."]


def test_wrong_saved_password_is_said_plainly(tmp_path):
    want = tennis.Want(day="2026-12-05", start="14:00")
    job, said, state, _ = run_tennis(tmp_path, want, {5: [14]}, saved_password="oops")
    assert job.status == "failed" and "didn't accept your saved password" in said[0]
    assert state["logins"] == 1  # tried once, didn't hammer the sign-in


def test_booking_opens_the_favourite_court_then_asks_before_confirming(tmp_path):
    from tests.test_online import Script
    want = tennis.Want(day="2026-12-05", start="14:00", end="16:00", book=True)
    # Courts 1 and 4 are both free 2-4: court 4 is a favourite, so that's the one.
    script = Script([("ask_user", {"question": "Court 4, today, 2 till 4, £16: shall I book it?", "final": True}),
                     ("finish", {"summary": "Booked court 4 today, 2 till 4.", "success": True})])
    job, said, state, picked = run_tennis(tmp_path, want, {1: [14, 15], 4: [14, 15]}, script=script,
                                          answers=["yes please"])
    assert picked == "Court 4 14"
    first = script.seen[0]
    assert "already signed in and clicked the free slot: Court 4" in first and "final=true" in first
    assert job.status == "done" and job.allowed_final == 1
