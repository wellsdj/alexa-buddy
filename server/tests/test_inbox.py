"""1.5: a read-only look at Gmail for Vinted, Claude and Matthew de Tere. Never opens a message, never changes anything."""
import asyncio
from datetime import datetime

import pytest

from buddy import intents
from buddy.brain import Conversation
from buddy.mailwatch import Inbox, spoken_new, tidy_subject
from tests.test_claude import make_brain


def run(c):
    return asyncio.run(c)


def header(uid, sender, subject):
    raw = f"From: {sender}\r\nSubject: {subject}\r\n\r\n".encode()
    return (f"{uid} (UID {uid} BODY[HEADER.FIELDS (FROM SUBJECT)] {{{len(raw)}}}".encode(), raw)


class FakeIMAP:
    """Records every command, so the tests can prove it only ever looks."""
    mailbox: list = []
    log: list = []
    validity = b"77"

    def __init__(self, host, timeout=None):
        FakeIMAP.log.append(("connect", host))

    def login(self, user, pw):
        FakeIMAP.log.append(("login", user))

    def select(self, box, readonly=False):
        FakeIMAP.log.append(("select", box, readonly))
        return "OK", [b"1"]

    def response(self, name):
        return name, [FakeIMAP.validity]

    def uid(self, command, *args):
        FakeIMAP.log.append((command,) + args)
        if command == "SEARCH":
            ids = b" ".join(str(u).encode() for u, _, _ in FakeIMAP.mailbox)
            return "OK", [ids]
        if command == "FETCH":
            want = {int(x) for x in args[0].split(",")}
            return "OK", [header(u, f, s) for u, f, s in FakeIMAP.mailbox if u in want] + [b")"]
        raise AssertionError(f"it must only look, but it tried {command}")

    def logout(self):
        FakeIMAP.log.append(("logout",))


@pytest.fixture
def inbox(settings):
    FakeIMAP.log = []
    FakeIMAP.mailbox = [(1, "Mum <mum@x.com>", "Hello"), (2, "Vinted <no-reply@vinted.co.uk>", "Old parcel")]
    settings.update({"email_address": "me@gmail.com"})
    settings.set_secret("GMAIL_APP_PASSWORD", "abcd efgh ijkl mnop")
    return Inbox(settings, imap=FakeIMAP)


def test_the_three_senders_match_however_the_from_line_is_written(inbox):
    for sender, label in [("Vinted <no-reply@vinted.co.uk>", "Vinted"), ("Claude <noreply@anthropic.com>", "Claude"),
                          ("Anthropic Team <team@mail.anthropic.com>", "Claude"), ("Matthew de Tere <m@x.com>", "Matthew de Tere"),
                          ("Matthew De Terre <m@x.com>", "Matthew de Tere"), ("matthew detere <m@x.com>", "Matthew de Tere"),
                          ("Matt Hew de Tere", None) if False else ("Matthew deTere <m@y.org>", "Matthew de Tere")]:
        assert inbox.match(sender) == label, sender
    for other in ("Mum <mum@x.com>", "Matthew Jones <mj@x.com>", "Amazon <a@amazon.co.uk>", "Matthews Bakery <b@x.com>"):
        assert inbox.match(other) is None, other


def test_first_look_only_learns_then_new_mail_is_reported_once(inbox):
    assert run(inbox.poll()) == []                                 # first look: learns, says nothing
    FakeIMAP.mailbox += [(3, "Vinted <no-reply@vinted.co.uk>", "Your parcel has shipped https://vinted.co.uk/track?id=1"),
                         (4, "Amazon <a@amazon.co.uk>", "Your order"), (5, "Claude <noreply@anthropic.com>", "Your receipt")]
    got = run(inbox.poll())
    assert got == [{"label": "Vinted", "subject": "Your parcel has shipped"}, {"label": "Claude", "subject": "Your receipt"}]
    assert run(inbox.poll()) == []                                 # never said twice


def test_it_only_ever_looks(inbox):
    run(inbox.poll())
    FakeIMAP.mailbox += [(3, "Vinted <v@vinted.com>", "Sold!")]
    run(inbox.poll())
    run(inbox.recent("vinted"))
    commands = {entry[0] for entry in FakeIMAP.log}
    assert commands <= {"connect", "login", "select", "SEARCH", "FETCH", "logout"}
    assert all(e[2] is True for e in FakeIMAP.log if e[0] == "select")          # opened read-only
    fetches = [e for e in FakeIMAP.log if e[0] == "FETCH"]
    assert fetches and all("BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)]" in e[2] for e in fetches)   # headers only, nothing marked read
    assert not any("TEXT" in str(e) or "RFC822" in str(e) for e in FakeIMAP.log)


def test_without_the_app_password_it_says_what_is_missing_and_does_not_connect(settings):
    FakeIMAP.log = []
    ib = Inbox(settings, imap=FakeIMAP)
    assert run(ib.poll()) == [] and not FakeIMAP.log
    assert "Gmail address" in run(ib.recent())
    settings.update({"email_address": "me@gmail.com"})
    assert "app password" in run(ib.recent()) and not ib.watching() and not FakeIMAP.log


def test_a_failed_login_is_quiet_and_remembered(inbox):
    import imaplib

    class Bad(FakeIMAP):
        def login(self, u, p):
            raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")
    ib = Inbox(inbox.settings, imap=Bad)
    assert run(ib.poll()) == [] and "login" in ib.last_error
    assert "couldn't reach" in run(ib.recent()) or "reach your Gmail" in run(ib.recent())


def test_on_demand_answer_counts_by_sender(inbox):
    FakeIMAP.mailbox = [(1, "Vinted <v@vinted.com>", "Sold!"), (2, "Vinted <v@vinted.com>", "Parcel sent"),
                        (3, "Mum <m@x.com>", "Hi"), (4, "Matthew de Tere <m@x.com>", "Lunch?")]
    said = run(inbox.recent(""))
    assert "2 from Vinted, the latest is Parcel sent" in said and "1 from Matthew de Tere" in said and "Claude" not in said.split(";")[0]
    assert run(inbox.recent("matthew")) == "In the last week: 1 from Matthew de Tere, the latest is Lunch?."
    assert run(inbox.recent("claude")).startswith("Nothing from Claude")


def test_the_spoken_heads_up():
    assert spoken_new([]) == ""
    assert spoken_new([{"label": "Vinted", "subject": "Sold!"}]) == "You've got an email from Vinted: Sold!."
    assert spoken_new([{"label": "Vinted", "subject": "a"}, {"label": "Claude", "subject": "b"}, {"label": "Vinted", "subject": "c"}]) \
        == "You've got 3 new emails, from Vinted and Claude."
    assert tidy_subject("Look https://evil.example/x?a=1 here") == "Look here"


@pytest.mark.parametrize("text,who", [("any emails from vinted", "vinted"), ("did matthew email me", "matthew"), ("any new emails", ""),
                                      ("check my emails", ""), ("have i got any mail from claude", "claude")])
def test_the_phrases(text, who):
    i = intents.match(text, datetime(2026, 12, 19, 10, 0))
    assert i is not None and i.name == "inbox" and i.args["who"] == who


def test_asking_answers_without_claude(settings, apis, claude, inbox):
    brain = make_brain(settings, apis, claude)
    FakeIMAP.mailbox = [(1, "Vinted <v@vinted.com>", "Sold!")]
    brain.inbox_fn = inbox.recent
    r = run(brain.handle("any emails from vinted", Conversation()))
    assert r.text.startswith("In the last week: 1 from Vinted") and not claude.requests


def test_health_names_the_missing_password():
    from buddy import health
    good = dict(claude={"key": True, "paused_for": 0, "last_error": ""}, groq={"key": False}, eleven={}, desk_units=1,
                disk_free_gb=50.0, internet=True)
    assert "Gmail app password" in health.spoken(health.check(**good, inbox="I can't watch your inbox until you add the Gmail app password in settings"))
