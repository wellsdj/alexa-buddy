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

# Texts to one person don't script Messages at all (Dec 2026: on a newer macOS, asking Messages for its accounts
# never answered, and forcing iMessage sent a text a Nokia could never receive). Buddy opens a new message the
# ordinary way (an sms: link, already addressed and typed), Messages picks iMessage or a normal text itself, and
# Buddy presses Return. Return is only pressed if Messages really is the app in front.
PRESS_RETURN_SCRIPT = """tell application "System Events"
  repeat 20 times
    try
      if frontmost of process "Messages" then
        delay 0.8
        if frontmost of process "Messages" then
          keystroke return
          return "pressed"
        end if
      end if
    end try
    delay 0.3
  end repeat
end tell
return "not pressed"
"""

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
    async def text(self, target: str, body: str, group: bool = False, sms: bool = False) -> str | None:
        """target: a phone number (or an iMessage email), or a group chat's name in Messages."""
        if group:
            await self._group_text(target, body)
            return None
        if self.line is not None and self.line.ready() and "@" not in target:
            from .twilio_line import LineError
            try:
                return await self.line.text(target, body)  # its id: the hub asks Twilio how it went
            except LineError as e:
                raise SendError(str(e))
        from urllib.parse import quote
        try:
            r = await asyncio.to_thread(self._run, ["open", f"sms:{target}&body={quote(body, safe='')}"],
                                        capture_output=True, text=True, timeout=15)
            if r.returncode != 0:
                raise RuntimeError((r.stderr or "").strip())
            p = await asyncio.to_thread(self._run, ["osascript", "-e", PRESS_RETURN_SCRIPT], capture_output=True,
                                        text=True, timeout=25)
        except Exception as e:  # noqa: BLE001
            log.warning("text failed: %s", str(e)[:200])
            raise SendError("The message didn't go: I couldn't open Messages on the Mac.")
        if p.returncode != 0 or (p.stdout or "").strip() != "pressed":
            log.warning("text ready but not sent: %s %s", (p.stdout or "").strip(), (p.stderr or "").strip()[:200])
            raise SendError("I've put the message ready in Messages on the Mac, but I couldn't press send. Press "
                            "Return there. To let me do it next time: System Settings, Privacy and Security, "
                            "Accessibility, and switch on Python, or Terminal.")
        log.info("text sent through Messages")

    async def _group_text(self, target: str, body: str) -> None:
        try:
            r = await asyncio.to_thread(self._run, ["osascript", "-e", GROUP_SCRIPT, body, target],
                                        capture_output=True, text=True, timeout=30)
        except Exception as e:  # noqa: BLE001
            log.warning("group text failed: %s", str(e)[:200])
            raise SendError("The message didn't go: Messages on the Mac didn't answer. Quit Messages, open it "
                            "again, and ask me once more.")
        if r.returncode != 0:
            err = (r.stderr or "").strip()
            log.warning("group text failed: %s", err)
            if "-1743" in err or "Not authorized" in err:
                raise SendError("The Mac hasn't let me use Messages yet. On the Mac, go to System Settings, Privacy "
                                "and Security, Automation, and allow Messages for Buddy, then ask again.")
            raise SendError(f"I couldn't find a group chat called {target} in Messages. Check its name there.")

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
