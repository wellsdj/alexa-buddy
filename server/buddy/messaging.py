"""Sending for you: email (your Gmail), texts (Buddy's own phone line) and calls (FaceTime on the Mac).

Nothing here decides anything: the brain reads the message back and only calls these after you say yes.
- Email: Gmail over SMTP with an app password you make in your Google account and paste into Buddy's settings
  (Settings > Keys: GMAIL_APP_PASSWORD), sent from "email_address" in settings.
- Texts: Buddy's phone line only (Twilio, see twilio_line.py). The Mac's Messages app is not used at all
  (Dec 2026: it hung on a newer macOS, needed Mac permissions, and couldn't say whether a text arrived).
- Calls: FaceTime on the Mac rings them through your iPhone; you talk through the Mac, until calls move to
  Buddy's phone line too.
"""
from __future__ import annotations

import asyncio
import logging
import smtplib
import subprocess
from email.message import EmailMessage

log = logging.getLogger("buddy.messaging")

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

class SendError(Exception):
    """Said to the user as it is: what went wrong, in plain words."""


class Messenger:
    def __init__(self, settings, run=subprocess.run, smtp=smtplib.SMTP_SSL, line=None):
        self.settings = settings
        self.line = line     # Buddy's own phone line (Twilio), if set up: texts to one person go through it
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
    async def text(self, phone: str, body: str) -> str:
        """Send a text through Buddy's own phone line. Returns its id: the hub asks the line how it went."""
        if self.line is None or not self.line.ready():
            raise SendError("Buddy's phone line isn't set up yet. In my settings, open Contacts and fill in "
                            "Buddy's phone line.")
        from .twilio_line import LineError
        try:
            return await self.line.text(phone, body)
        except LineError as e:
            raise SendError(str(e))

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
