"""Buddy's own phone line (Twilio): texts that really report back.

Set up on the Contacts tab: the Account SID and the phone number (settings), and the Auth Token (kept with the
other keys, never sent back to the page). When all three are there, texts to one person go through Twilio instead
of the Mac's Messages app (which Buddy no longer uses at all):
- sending returns at once, and a few seconds later Twilio says delivered, or failed and why (phone off, no such
  number, a landline...), which Buddy says out loud;
- texts sent TO Buddy's number are picked up by asking Twilio every few seconds (nothing has to reach the Mac from
  the internet for this).
Texts come from Buddy's number, not yours. On a trial account Twilio only texts numbers you've verified in its
console, and adds "Sent from your Twilio trial account" to each message.

Calls through Buddy's own speaker are the next step: they need Twilio to reach the Mac (a tunnel), not built yet.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

import httpx

log = logging.getLogger("buddy.twilio")

API = "https://api.twilio.com/2010-04-01/Accounts"
# Twilio's error numbers, in plain words (https://www.twilio.com/docs/api/errors).
WHY = {
    21211: "that isn't a real phone number",
    21214: "that number can't get texts",
    21408: "my phone line isn't allowed to text that country yet",
    21608: "my phone line is still on its free trial, so it can only text numbers verified in Twilio",
    21610: "they've blocked texts from my number",
    21614: "that number can't get texts: it looks like a landline",
    30003: "their phone is switched off or has no signal",
    30004: "they've blocked texts from my number",
    30005: "that number doesn't exist any more",
    30006: "that's a landline, or their network can't take texts",
    30007: "their network blocked it as spam",
    30008: "the network couldn't deliver it",
    21215: "my phone line isn't allowed to call that country yet",
    21216: "my phone line isn't allowed to call that number",
    21217: "that isn't a real phone number",
    21219: "my phone line is still on its free trial, so it can only call numbers verified in Twilio",
}


class LineError(Exception):
    """Said to the user as it is."""


def e164(number: str, country: str = "44") -> str:
    """ "07700 900123" -> "+447700900123". Twilio only takes numbers written the international way."""
    n = re.sub(r"[^\d+]", "", number or "")
    if n.startswith("00"):
        n = "+" + n[2:]
    if n.startswith("0"):
        n = "+" + country + n[1:]
    return n if n.startswith("+") else ("+" + n if n else "")


class TwilioLine:
    def __init__(self, settings, request=None):
        self.settings = settings
        self._request = request or self._http  # swapped in tests: nothing is ever really sent there
        self.seen: set[str] | None = None  # texts already announced (None until the first look)

    def ready(self) -> bool:
        return bool(self.settings["twilio_account_sid"] and self.settings["twilio_number"]
                    and self.settings.secret("TWILIO_AUTH_TOKEN"))

    async def _http(self, method: str, path: str, data: dict | None = None, params: dict | None = None) -> dict:
        sid = self.settings["twilio_account_sid"].strip()
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.request(method, f"{API}/{sid}/{path}", data=data, params=params,
                                auth=(sid, self.settings.secret("TWILIO_AUTH_TOKEN")))
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code >= 400:
            body.setdefault("code", r.status_code)
            body["http_error"] = r.status_code
        return body

    @staticmethod
    def why(code) -> str:
        try:
            return WHY.get(int(code), "")
        except (TypeError, ValueError):
            return ""

    def _refusal(self, r: dict) -> str:
        """Why Twilio said no, in plain words (Dec 2026: "Twilio wouldn't take it" hid that it was a trial limit)."""
        why = self.why(r.get("code"))
        if why:
            return why
        said = str(r.get("message") or "")
        if "trial" in said.lower():
            return "my phone line is still on Twilio's free trial, which doesn't allow this. Upgrading the account fixes it"
        return "Twilio wouldn't take it" + (f" ({said[:120].rstrip('. ')})" if said else "")

    async def text(self, to: str, body: str) -> str:
        """Hand a text to Twilio. Returns its id (for `result` later). Raises LineError if Twilio refused it."""
        try:
            r = await self._request("POST", "Messages.json", data={
                "To": e164(to), "From": e164(self.settings["twilio_number"]), "Body": body})
        except Exception as e:  # noqa: BLE001
            log.warning("twilio text failed: %s", e)
            raise LineError("The message didn't go: I couldn't reach my phone line. Check the internet.")
        if r.get("http_error"):
            log.warning("twilio refused the text: %s %s", r.get("code"), r.get("message"))
            if r["http_error"] == 401:
                raise LineError("The message didn't go: Twilio didn't accept my details. Check the Account SID and "
                                "Auth Token on the Contacts page.")
            raise LineError("The message didn't go: " + self._refusal(r) + ".")
        return r.get("sid", "")

    # ---------- calls ----------
    async def call(self, to: str, twiml: str, ring_for_s: int = 45) -> str:
        """Ask Twilio to ring a number and follow `twiml` when it's answered. Returns the call's id."""
        try:
            r = await self._request("POST", "Calls.json", data={
                "To": e164(to), "From": e164(self.settings["twilio_number"]), "Twiml": twiml,
                "Timeout": str(ring_for_s)})
        except Exception as e:  # noqa: BLE001
            log.warning("twilio call failed: %s", e)
            raise LineError("I couldn't start the call: I couldn't reach my phone line. Check the internet.")
        if r.get("http_error"):
            log.warning("twilio refused the call: %s %s", r.get("code"), r.get("message"))
            if r["http_error"] == 401:
                raise LineError("I couldn't start the call: Twilio didn't accept my details. Check the Phone line "
                                "tab in my settings.")
            raise LineError("I couldn't start the call: " + self._refusal(r) + ".")
        return r.get("sid", "")

    async def call_status(self, sid: str) -> str:
        """queued, ringing, in-progress, completed, busy, no-answer, failed or canceled ('' if Twilio can't say)."""
        try:
            return (await self._request("GET", f"Calls/{sid}.json")).get("status", "")
        except Exception as e:  # noqa: BLE001
            log.info("twilio call check failed: %s", e)
            return ""

    async def hang_up(self, sid: str) -> None:
        try:
            await self._request("POST", f"Calls/{sid}.json", data={"Status": "completed"})
        except Exception as e:  # noqa: BLE001
            log.info("twilio hang-up failed: %s", e)

    async def result(self, sid: str) -> tuple[bool | None, str]:
        """(delivered?, why not). None while it's still on its way."""
        try:
            r = await self._request("GET", f"Messages/{sid}.json")
        except Exception as e:  # noqa: BLE001
            log.info("twilio status check failed: %s", e)
            return None, ""
        status = r.get("status", "")
        if status == "delivered":
            return True, ""
        if status in ("failed", "undelivered"):
            return False, self.why(r.get("error_code")) or "the network couldn't deliver it"
        return None, ""

    async def incoming(self) -> list[dict]:
        """Texts sent to Buddy's number since the last look: [{"from": "+44...", "text": ...}], oldest first."""
        since = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        try:
            r = await self._request("GET", "Messages.json", params={
                "To": e164(self.settings["twilio_number"]), "DateSent>": since, "PageSize": 30})
        except Exception as e:  # noqa: BLE001
            log.info("twilio inbox check failed: %s", e)
            return []
        if r.get("http_error"):
            return []
        msgs = [m for m in r.get("messages", []) if str(m.get("direction", "")).startswith("inbound")]
        if self.seen is None:  # the first look: what's already there isn't news
            self.seen = {m.get("sid", "") for m in msgs}
            return []
        new = [m for m in msgs if m.get("sid") not in self.seen]
        self.seen |= {m.get("sid", "") for m in new}
        return [{"from": m.get("from", ""), "text": (m.get("body") or "").strip()} for m in reversed(new)]
