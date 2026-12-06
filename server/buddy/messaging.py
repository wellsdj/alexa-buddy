"""Sending for you: email (your Gmail), texts and calls (the Mac's Messages and FaceTime apps).

Nothing here decides anything: the brain reads the message back and only calls these after you say yes.
- Email: Gmail over SMTP with an app password you make in your Google account and paste into Buddy's settings
  (Settings > Keys: GMAIL_APP_PASSWORD), sent from "email_address" in settings.
- Texts: the Messages app, as you (iMessage, or SMS through your iPhone). A group text goes to the group chat with
  that name in Messages. The first time, the Mac asks whether Buddy may control Messages: click OK.
- Calls: FaceTime on the Mac rings them through your iPhone; you talk through the Mac. (Not through Buddy's own
  speaker: that would need a paid phone service.)
"""
from __future__ import annotations

import asyncio
import logging
import smtplib
import subprocess
from email.message import EmailMessage

log = logging.getLogger("buddy.messaging")

TEXT_SCRIPT = """on run argv
  set theText to item 1 of argv
  set target to item 2 of argv
  tell application "Messages"
    try
      set svc to 1st account whose service type = iMessage
      send theText to participant target of svc
    on error
      set svc to 1st account whose service type = SMS
      send theText to participant target of svc
    end try
  end tell
end run"""

GROUP_SCRIPT = """on run argv
  set theText to item 1 of argv
  set target to item 2 of argv
  tell application "Messages"
    send theText to (1st chat whose name = target)
  end tell
end run"""


class SendError(Exception):
    """Said to the user as it is: what went wrong, in plain words."""


class Messenger:
    def __init__(self, settings, run=subprocess.run, smtp=smtplib.SMTP_SSL):
        self.settings = settings
        self._run = run      # swapped in tests: nothing is ever really sent there
        self._smtp = smtp

    # ---------- email ----------
    def email_ready(self) -> str:
        """'' if email can be sent, else what's missing (said to the user)."""
        if not self.settings["email_address"]:
            return "I need your Gmail address first: add it in Buddy's settings, under Email."
        if not self.settings.secret("GMAIL_APP_PASSWORD"):
            return ("I need a Gmail app password first. Make one in your Google account (search 'app passwords'), "
                    "then paste it into Buddy's settings under Keys.")
        return ""

    async def email(self, to: str, subject: str, body: str) -> None:
        missing = self.email_ready()
        if missing:
            raise SendError(missing)
        msg = EmailMessage()
        msg["From"] = self.settings["email_address"]
        msg["To"] = to
        msg["Subject"] = subject or "From " + (self.settings["user_name"] or "me")
        msg.set_content(body)

        def send():
            with self._smtp("smtp.gmail.com", 465, timeout=20) as s:
                s.login(self.settings["email_address"], self.settings.secret("GMAIL_APP_PASSWORD").replace(" ", ""))
                s.send_message(msg)
        try:
            await asyncio.to_thread(send)
        except smtplib.SMTPAuthenticationError:
            raise SendError("Gmail didn't accept the app password. Make a new one and paste it into my settings.")
        except Exception as e:  # noqa: BLE001
            log.warning("email failed: %s", e)
            raise SendError("The email didn't go: I couldn't reach Gmail. Check the internet and try again.")

    # ---------- texts ----------
    async def text(self, target: str, body: str, group: bool = False) -> None:
        """target: a phone number, or a group chat's name in Messages."""
        script = GROUP_SCRIPT if group else TEXT_SCRIPT
        try:
            r = await asyncio.to_thread(self._run, ["osascript", "-e", script, body, target],
                                        capture_output=True, text=True, timeout=30)
        except Exception as e:  # noqa: BLE001
            log.warning("text failed: %s", e)
            raise SendError("The message didn't go: I couldn't open Messages on the Mac.")
        if r.returncode != 0:
            err = (r.stderr or "").strip()
            log.warning("text failed: %s", err)
            if "-1743" in err or "Not authorized" in err:
                raise SendError("The Mac hasn't let me use Messages yet. On the Mac, go to System Settings, Privacy "
                                "and Security, Automation, and allow Messages for Buddy, then ask again.")
            if group:
                raise SendError(f"I couldn't find a group chat called {target} in Messages. Check its name there.")
            raise SendError("Messages wouldn't send that. Check Messages is signed in on the Mac.")

    # ---------- calls ----------
    async def call(self, phone: str) -> None:
        try:
            r = await asyncio.to_thread(self._run, ["open", f"tel:{phone}"], capture_output=True, text=True,
                                        timeout=15)
        except Exception as e:  # noqa: BLE001
            log.warning("call failed: %s", e)
            raise SendError("I couldn't start the call on the Mac.")
        if r.returncode != 0:
            raise SendError("The Mac couldn't start the call. Check FaceTime is set up for calls from your iPhone.")
