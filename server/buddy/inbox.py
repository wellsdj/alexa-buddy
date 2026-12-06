"""Texts coming in, and whether a text Buddy sent really went.

The Mac's Messages app keeps its history in ~/Library/Messages/chat.db. Buddy only ever reads it (never writes),
and only looks at people in your Contacts. The Mac guards that file: Buddy can read it only once you allow it
under System Settings > Privacy & Security > Full Disk Access (for the app that runs Buddy, usually Terminal).
Until then `ok` is False and Buddy simply can't tell (it says so on the Contacts page).

What Messages does NOT record: whether a phone call connected, was busy or was switched off. That needs a phone
service of Buddy's own (see messaging.py).
"""
from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path

log = logging.getLogger("buddy.inbox")

CHAT_DB = Path.home() / "Library" / "Messages" / "chat.db"
APPLE_EPOCH = 978307200  # Messages counts time from 1 Jan 2001


def _tail(number: str) -> str:
    """The last 9 digits: "07700 900123" and "+447700900123" are the same phone."""
    digits = "".join(ch for ch in (number or "") if ch.isdigit())
    return digits[-9:] if len(digits) >= 9 else ""


def _when(raw: int) -> float:
    return (raw / 1e9 if raw > 1e12 else raw) + APPLE_EPOCH


class Inbox:
    def __init__(self, contacts, path: Path = CHAT_DB):
        self.contacts = contacts
        self.path = Path(path)
        self.ok = False
        self.why = ""
        self.last_row = None  # the newest message seen; None until the first look (old texts aren't announced)

    def _open(self) -> sqlite3.Connection | None:
        try:
            db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=2)
            db.execute("select 1 from message limit 1")
            self.ok, self.why = True, ""
            return db
        except Exception as e:  # noqa: BLE001 - not allowed (Full Disk Access), or no Messages on this computer
            if self.ok or not self.why:
                log.info("can't read the Messages history: %s", e)
            self.ok, self.why = False, str(e)
            return None

    def _who(self, handle: str):
        t = _tail(handle)
        if not t:
            return None
        return next((c for c in self.contacts.list() if not c.group and _tail(c.phone) == t), None)

    def new_messages(self) -> list[dict]:
        """Texts that arrived since the last look, from people in Contacts: [{"contact", "text"}], oldest first."""
        db = self._open()
        if db is None:
            return []
        try:
            top = db.execute("select coalesce(max(ROWID), 0) from message").fetchone()[0]
            if self.last_row is None:
                self.last_row = top
                return []
            rows = db.execute(
                "select m.ROWID, h.id, m.text from message m join handle h on h.ROWID = m.handle_id "
                "where m.ROWID > ? and m.is_from_me = 0 order by m.ROWID", (self.last_row,)).fetchall()
            self.last_row = top
        except Exception as e:  # noqa: BLE001
            log.info("reading new messages failed: %s", e)
            return []
        finally:
            db.close()
        out = []
        for _, handle, text in rows:
            c = self._who(handle)
            if c is not None:
                out.append({"contact": c, "text": (text or "").strip()})
        return out

    def sent_ok(self, phone: str, since: float) -> bool | None:
        """Did the text to this number, sent after `since`, go? True, False (Messages marked it failed), or None
        if Buddy can't tell (no access, or Messages hasn't recorded it yet)."""
        db = self._open()
        if db is None:
            return None
        try:
            rows = db.execute(
                "select h.id, m.date, m.error, m.is_sent, m.is_delivered from message m "
                "join handle h on h.ROWID = m.handle_id where m.is_from_me = 1 order by m.ROWID desc limit 30"
            ).fetchall()
        except Exception as e:  # noqa: BLE001
            log.info("checking a sent message failed: %s", e)
            return None
        finally:
            db.close()
        for handle, date, error, is_sent, is_delivered in rows:
            if _tail(handle) == _tail(phone) and _when(date or 0) >= since - 5:
                if error:
                    return False
                return True if (is_sent or is_delivered) else None
        return None
