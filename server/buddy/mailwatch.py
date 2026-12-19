"""A read-only look at your Gmail (1.5): Buddy tells you when mail arrives from the senders you care about.

Read only, by design: it opens the inbox read-only, asks for the From and Subject lines only (BODY.PEEK, so nothing is
marked as read), never opens a message, never sends, moves or deletes anything. Whose mail matters is the setting
`inbox_watch` (a label to say, and a pattern matched against the From line): Vinted, Claude and Matthew de Tere to start.
It needs your Gmail address and the Gmail app password (Settings > Keys), the same one used for sending."""
from __future__ import annotations

import asyncio
import imaplib
import json
import logging
import re
import time
from email import message_from_bytes
from email.header import decode_header, make_header
from pathlib import Path

log = logging.getLogger("buddy.inbox")

HOST = "imap.gmail.com"
MAX_FETCH = 60


def _text(value) -> str:
    try:
        return " ".join(str(make_header(decode_header(str(value or "")))).split())
    except Exception:  # noqa: BLE001 - a badly encoded header is just shown as it is
        return " ".join(str(value or "").split())


def tidy_subject(s: str) -> str:
    s = re.sub(r"https?://\S+", "", s or "")
    return " ".join(s.split())[:90]


class Inbox:
    def __init__(self, settings, imap=imaplib.IMAP4_SSL):
        self.settings = settings
        self._imap = imap
        self.path = Path(settings.data_dir) / "inbox.json"
        self.last_error = ""

    # ---------- what it needs ----------
    def missing(self) -> str:
        if not self.settings["email_address"]:
            return "I need your Gmail address first: add it in Buddy's settings, under Email."
        if not self.settings.secret("GMAIL_APP_PASSWORD"):
            return "I need the Gmail app password first: paste it into Buddy's settings under Keys."
        return ""

    def watching(self) -> bool:
        return bool(self.settings["inbox_on"]) and not self.missing()

    def rules(self) -> list[tuple[str, re.Pattern]]:
        out = []
        for r in self.settings["inbox_watch"] or []:
            try:
                out.append((str(r["label"]), re.compile(str(r["pattern"]), re.I)))
            except (KeyError, TypeError, re.error):
                continue
        return out

    def match(self, sender: str) -> str | None:
        for label, pat in self.rules():
            if pat.search(sender or ""):
                return label
        return None

    # ---------- state ----------
    def _state(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, st: dict) -> None:
        try:
            self.path.write_text(json.dumps(st))
        except OSError:
            pass

    # ---------- talking to Gmail (blocking: run in a thread) ----------
    def _connect(self):
        m = self._imap(HOST, timeout=20) if self._imap is imaplib.IMAP4_SSL else self._imap(HOST)
        m.login(self.settings["email_address"], self.settings.secret("GMAIL_APP_PASSWORD").replace(" ", ""))
        typ, _ = m.select("INBOX", readonly=True)
        if typ != "OK":
            raise imaplib.IMAP4.error("couldn't open the inbox")
        return m

    @staticmethod
    def _uids(m, *criteria) -> list[int]:
        typ, data = m.uid("SEARCH", None, *criteria)
        if typ != "OK" or not data or not data[0]:
            return []
        return [int(x) for x in data[0].split()]

    @staticmethod
    def _headers(m, uids: list[int]) -> list[dict]:
        out = []
        if not uids:
            return out
        typ, data = m.uid("FETCH", ",".join(str(u) for u in uids), "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])")
        if typ != "OK":
            return out
        for item in data:
            if not isinstance(item, tuple):
                continue
            uid = re.search(rb"UID (\d+)", item[0])
            msg = message_from_bytes(item[1])
            out.append({"uid": int(uid.group(1)) if uid else 0, "from": _text(msg.get("From")),
                        "subject": tidy_subject(_text(msg.get("Subject")))})
        return out

    def _new_blocking(self) -> list[dict]:
        m = self._connect()
        try:
            st = self._state()
            validity = m.response("UIDVALIDITY")[1]
            validity = validity[0].decode() if validity and validity[0] else ""
            every = self._uids(m, "ALL")
            top = max(every) if every else 0
            if "uid" not in st or st.get("validity") != validity:     # first look: learn what's there, say nothing
                self._save({"uid": top, "validity": validity})
                return []
            fresh = [u for u in every if u > st["uid"]][-MAX_FETCH:]
            found = self._headers(m, fresh)
            self._save({"uid": max(top, st["uid"]), "validity": validity})
            return found
        finally:
            try:
                m.logout()
            except Exception:  # noqa: BLE001
                pass

    def _recent_blocking(self, days: int) -> list[dict]:
        m = self._connect()
        try:
            since = time.strftime("%d-%b-%Y", time.gmtime(time.time() - days * 86400))
            uids = self._uids(m, "SINCE", since)[-200:]
            return self._headers(m, uids)
        finally:
            try:
                m.logout()
            except Exception:  # noqa: BLE001
                pass

    # ---------- what Buddy uses ----------
    async def poll(self) -> list[dict]:
        """New mail from the senders you watch: [{label, subject}]. Nothing on the first look (it only learns)."""
        if not self.watching():
            return []
        try:
            found = await asyncio.to_thread(self._new_blocking)
            self.last_error = ""
        except (imaplib.IMAP4.error, OSError) as e:
            self.last_error = "Gmail didn't accept the login" if "AUTH" in str(e).upper() else "couldn't reach Gmail"
            log.info("inbox look failed: %s", e)
            return []
        out = []
        for h in found:
            label = self.match(h["from"])
            if label:
                out.append({"label": label, "subject": h["subject"]})
        return out

    async def recent(self, who: str = "", days: int = 7) -> str:
        """The answer to "any emails from Vinted?": counts and the latest subject, from the last week."""
        missing = self.missing()
        if missing:
            return missing
        try:
            found = await asyncio.to_thread(self._recent_blocking, days)
        except (imaplib.IMAP4.error, OSError) as e:
            log.info("inbox look failed: %s", e)
            return "I couldn't reach your Gmail just now."
        want = (who or "").lower().strip()
        buckets: dict[str, list[str]] = {}
        for h in found:
            label = self.match(h["from"])
            if label and (not want or want in label.lower() or want in h["from"].lower()):
                buckets.setdefault(label, []).append(h["subject"])
        labels = [l for l, _ in self.rules() if not want or want in l.lower() or any(want in h["from"].lower() for h in found)]
        parts = []
        for label in labels:
            subs = buckets.get(label)
            if subs:
                parts.append(f"{len(subs)} from {label}, the latest is {subs[-1]}" if subs[-1] else f"{len(subs)} from {label}")
        if not parts:
            names = ", ".join(l for l in labels) or "the people you watch"
            return f"Nothing from {names} in the last {days} days."
        return "In the last week: " + "; ".join(parts) + "."


def spoken_new(items: list[dict]) -> str:
    """What to say when new mail arrives: one line, a few at most."""
    if not items:
        return ""
    if len(items) == 1:
        i = items[0]
        return f"You've got an email from {i['label']}" + (f": {i['subject']}." if i["subject"] else ".")
    labels = []
    for i in items:
        if i["label"] not in labels:
            labels.append(i["label"])
    return f"You've got {len(items)} new emails, from " + " and ".join(labels) + "."
