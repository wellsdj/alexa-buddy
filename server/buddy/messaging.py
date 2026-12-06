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
  set theTarget to item 2 of argv
  set sendAs to item 3 of argv
  tell application "Messages"
    if sendAs is "sms" then
      set theService to 1st account whose service type = SMS
      send theText to participant theTarget of theService
    else
      try
        set theService to 1st account whose service type = iMessage
        send theText to participant theTarget of theService
      on error
        set theService to 1st account whose service type = SMS
        send theText to participant theTarget of theService
      end try
    end if
  end tell
end run"""

# After "open tel:..." FaceTime shows a small "Call" button: press it, so the phone really rings.
PRESS_CALL_SCRIPT = """tell application "System Events"
  repeat 25 times
    try
      tell process "FaceTime"
        click (first button of window 1 whose name is "Call")
      end tell
      return "pressed"
    end try
    delay 0.3
  end repeat
end tell
return "not pressed"
"""

GROUP_SCRIPT = """on run argv
  set theText to item 1 of argv
  set theTarget to item 2 of argv
  tell application "Messages"
    send theText to (1st chat whose name = theTarget)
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
    async def text(self, target: str, body: str, group: bool = False, sms: bool = False) -> None:
        """target: a phone number, or a group chat's name in Messages. sms: not an iPhone, so a normal text
        (Dec 2026: a text to a Nokia went off as an iMessage, which Messages accepted and never delivered)."""
        args = ["osascript", "-e", GROUP_SCRIPT, body, target] if group else [
            "osascript", "-e", TEXT_SCRIPT, body, target, "sms" if sms else "imessage"]
        try:
            r = await asyncio.to_thread(self._run, args, capture_output=True, text=True, timeout=30)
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
            if sms or "SMS" in err:
                raise SendError("The Mac can't send normal texts yet. On your iPhone, open Settings, Messages, Text "
                                "Message Forwarding, and switch on this Mac. Then ask me again.")
            raise SendError("Messages wouldn't send that. Check Messages is signed in on the Mac.")
        log.info("text handed to Messages (%s)", "group" if group else "sms" if sms else "imessage")

    # ---------- calls ----------
    async def call(self, phone: str) -> bool:
        """Start a call through the iPhone. True if it's ringing; False if the Mac is waiting for a click on Call."""
        try:
            r = await asyncio.to_thread(self._run, ["open", f"tel:{phone}"], capture_output=True, text=True,
                                        timeout=15)
        except Exception as e:  # noqa: BLE001
            log.warning("call failed: %s", e)
            raise SendError("I couldn't start the call on the Mac.")
        if r.returncode != 0:
            raise SendError("The Mac couldn't start the call. Check FaceTime is set up for calls from your iPhone.")
        try:
            p = await asyncio.to_thread(self._run, ["osascript", "-e", PRESS_CALL_SCRIPT], capture_output=True,
                                        text=True, timeout=20)
            pressed = p.returncode == 0 and (p.stdout or "").strip() == "pressed"
            if not pressed:
                log.info("couldn't press Call: %s %s", (p.stdout or "").strip(), (p.stderr or "").strip()[:200])
            return pressed
        except Exception as e:  # noqa: BLE001
            log.info("couldn't press Call: %s", e)
            return False
