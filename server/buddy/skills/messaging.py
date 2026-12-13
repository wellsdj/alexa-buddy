"""Texting, emailing and phoning their contacts."""
from __future__ import annotations

import copy
import re

from .base import NO, Reply, YES


# "call Nokia", "can you ring my dad?": no need to ask Claude, and nothing for it to get wrong.
CALL_REQUEST = re.compile(r"^(?:(?:um+|uh+|er+|okay|ok|so|now|right|and|thanks?|thank you|hey buddy|buddy|please|"
                          r"can you|could you|will you|would you)[,.!]?\s+)*(?:call|ring|phone)\s+(?:up\s+)?"
                          r"(.{2,40}?)(?:\s+(?:for me|please|now|up))*[.?!]*$", re.I)

# "text Nokia hello", "message my dad I'm on my way": who, then what, with no need for Claude.
TEXT_REQUEST = re.compile(r"^(?:(?:um+|uh+|er+|okay|ok|so|now|right|and|thanks?|thank you|hey buddy|buddy|please|"
                          r"can you|could you|will you|would you)[,.!]?\s+)*(?:send (?:a )?(?:text|message) to|"
                          r"text|message)\s+(.+)$", re.I)

TEXT_JOIN = re.compile(r"^(?:saying|to say|that says|that|and say|say|:|,)\s+", re.I)


def without_texting(tool: dict) -> dict:
    """contact_someone with no mention of texts (the texting_on setting is off)."""
    tool = copy.deepcopy(tool)
    f = tool["function"]
    f["description"] = f["description"].replace("Email, text or phone", "Email or phone")
    f["parameters"]["properties"]["how"]["enum"] = ["email", "call"]
    return tool


class MessagingSkill:
    TOOLS = [
        {"type": "function", "function": {
            "name": "contact_someone", "description": "Email, text or phone one of the user's contacts. "
            "Call it straight away, without asking 'shall I send it?' yourself: the tool reads the message back "
            "and asks, and only sends when they say yes. The message is the user's "
            "own words (fix only plain mishearings, and turn 'tell him I'm late' into 'I'm running late'). If they "
            "haven't said who, or what to say, ask first (name the contacts you have).",
            "parameters": {"type": "object", "properties": {
                "how": {"type": "string", "enum": ["text", "email", "call"]},
                "who": {"type": "string", "description": "as they said it: 'dad', 'my father', 'Emma'"},
                "message": {"type": "string", "description": "what to send (not for a call)"},
                "subject": {"type": "string", "description": "email subject: a few words, if they didn't give one"}},
                "required": ["how", "who"]}}},
    ]

    async def _contact(self, a: dict, conv: Conversation) -> tuple[str, str, list]:
        """Find who they mean and get it ready; it's only sent after they say yes (_send_pending)."""
        from ..contacts import find
        how, who = a.get("how", "text"), str(a.get("who", "")).strip()
        if how == "text" and not self.settings["texting_on"]:
            return "error: you can't send that. You can email them or phone them.", "", []
        book = getattr(self, "contacts", None)
        if book is None or not book.list():
            return ("error: no contacts saved yet. Tell them to add people in Buddy's settings, Contacts tab "
                    "(name, how they know them, number, email)."), "", []
        people = "\n".join(m.text for m in self.memory.list() if m.category == "people")  # just that category
        c = await find(book, who, self.llm, people)
        if c is None:
            return (f"error: no contact matches '{who}'. Contacts: {book.summary()}. Ask who they mean, or say they "
                    "can add them in Buddy's settings, Contacts tab."), "", []
        message = str(a.get("message", "")).strip()
        if how == "call":
            if c.group:
                return "error: Buddy can't call a group. Offer to text the group, or call one person.", "", []
            if not c.phone:
                return f"error: no phone number saved for {c.name}. They can add it in Buddy's settings, Contacts.", "", []
            conv.pending = {"intent": "send", "how": "call", "id": c.id}
            return "ok: asked them to confirm", f"Call {c.name} now?", []
        if not message:
            return f"error: ask them what to say to {c.name}", "", []
        if how == "email":
            if c.group or not c.email:
                return (f"error: no email address saved for {c.name}"
                        + (f" (you could text them: {', '.join(c.has())})" if c.has() else "")
                        + ". They can add it in Buddy's settings, Contacts."), "", []
            missing = self.messenger.email_ready()
            if missing:
                return f"error: email isn't set up. Tell them: {missing}", "", []
            subject = str(a.get("subject", "")).strip()
            conv.pending = {"intent": "send", "how": "email", "id": c.id, "message": message, "subject": subject}
            return "ok: read back, waiting for yes", f'Here\'s the email to {c.name}: "{message}". Shall I send it?', []
        if c.group:
            return ("error: Buddy can't text a group chat: its phone line texts one person at a time. Offer to "
                    "text one of them."), "", []
        if not c.phone:
            return (f"error: no mobile number saved for {c.name}"
                    + (" (you could email them)" if c.email else "") + ". They can add it in Buddy's settings."), "", []
        conv.pending = {"intent": "send", "how": "text", "id": c.id, "message": message}
        return "ok: read back, waiting for yes", f'Here\'s the message to {c.name}: "{message}". Send it?', []

    async def _text_quick(self, text: str, conv: Conversation, ctx: dict) -> Reply | None:
        """ "Text Nokia hello": the longest run of words after "text" that is one saved contact is who; the rest is
        the message, word for word. One read-back, then it's sent on a yes (Dec 2026: Claude asked "shall I send
        it?" itself and then the read-back asked again)."""
        m = TEXT_REQUEST.match(text.strip())
        book = getattr(self, "contacts", None)
        if not m or book is None or not self.settings["texting_on"]:
            return None
        words = m.group(1).split()
        for n in range(min(4, len(words) - 1), 0, -1):
            who = " ".join(words[:n]).strip(",.:")
            if len(book.match(who, strict=True)) != 1:
                continue
            message = TEXT_JOIN.sub("", " ".join(words[n:])).strip()
            if len(message) < 2:
                return None
            message = message[0].upper() + message[1:]
            _, confirm, _ = await self._contact({"how": "text", "who": who, "message": message}, conv)
            ctx.setdefault("tools", []).append("contact_someone")
            return Reply(confirm, intent="send", follow_up=True) if confirm else None
        return None

    async def _call_quick(self, text: str, conv: Conversation, ctx: dict) -> Reply | None:
        """ "Call Nokia" for a saved contact: asked and answered without Claude."""
        m = CALL_REQUEST.match(text.strip())
        book = getattr(self, "contacts", None)
        if not m or book is None or len(book.match(m.group(1))) != 1:
            return None
        _, confirm, _ = await self._contact({"how": "call", "who": m.group(1)}, conv)
        ctx.setdefault("tools", []).append("contact_someone")
        return Reply(confirm, intent="send", follow_up=True) if confirm else None

    async def _send_pending(self, text: str, p: dict) -> Reply | None:
        from ..messaging import SendError
        t = text.strip().lower()
        if NO.search(t) or re.search(r"\b(cancel|don'?t send|stop|wait|hold on|never mind|forget it)\b", t):
            return Reply("Okay, I haven't sent it." if p["how"] != "call" else "Okay, no call.", intent="send")
        # A plain yes only: "yes, but add..." is a change, so it's redone rather than sent as it was.
        if not ((YES.search(t) or re.search(r"\b(send( it)?|call (him|her|them)|go)\b", t))
                and len(t.split()) <= 5 and not re.search(r"\b(but|change|instead|add|actually|say|make it)\b", t)):
            return None
        c = self.contacts.get(p["id"]) if getattr(self, "contacts", None) else None
        if c is None:
            return Reply("Sorry, I can't find that contact any more.", intent="send")
        try:
            if p["how"] == "call":
                if not self.messenger.line_ready():
                    return Reply("Buddy's phone line isn't set up yet. In my settings, open the Phone line tab.",
                                 intent="send")
                # The hub rings them through Buddy's phone line; you talk through the desk unit.
                return Reply(f"Calling {c.name}.", [{"type": "sound", "name": "calling"},
                                                    {"type": "call", "name": c.name, "phone": c.phone}],
                             intent="send")
            if p["how"] == "email":
                await self.messenger.email(c.email, p.get("subject", ""), p["message"])
                return Reply(f"Sent the email to {c.name}.", [{"type": "sound", "name": "message_sent"}],
                             intent="send")
            sid = await self.messenger.text(c.phone, p["message"])
            return Reply(f"Sent to {c.name}.", [{"type": "sound", "name": "message_sent"},
                                                {"type": "sent_text", "name": c.name, "phone": c.phone, "sid": sid}],
                         intent="send")
        except SendError as e:
            return Reply(str(e), intent="send")

    async def tool_contact_someone(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        return await self._contact(a, conv)
